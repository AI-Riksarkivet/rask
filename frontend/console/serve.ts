/**
 * The console's static server: the built single-page app, its runtime config and its security headers.
 *
 *  - A path that is no file in `build/` answers `index.html`, which routes in the browser. `/api/*`
 *    answers 404 instead: the Gateway routes it to the services, so one arriving here has no route, and
 *    a 200 of HTML would hide that.
 *  - `/config.json` is the file at `$CONSOLE_CONFIG_FILE`, read once at start.
 *  - The content security policy SvelteKit wrote into `index.html` at build is sent as a header, with the
 *    issuer's origin in `connect-src` and `frame-ancestors 'none'`, which a meta tag cannot carry. The
 *    meta tag is removed, because a browser enforces both policies and the meta one would still block a
 *    cross-origin issuer.
 *  - A file is sent as the `.br` or `.gz` the build wrote beside it, where the request accepts one.
 *    `index.html` is compressed here at start, because the one the build compressed still holds the meta tag.
 *  - On SIGTERM it stops accepting, answers the requests in flight (`server.stop()` with no argument
 *    waits for them) and exits 0.
 */
import { join, normalize } from 'node:path';
import { brotliCompressSync, gzipSync } from 'node:zlib';

const ROOT = join(import.meta.dir, 'build');
const PORT = Number(process.env.PORT ?? 3000);
const CONFIG_FILE = process.env.CONSOLE_CONFIG_FILE ?? '';

const META_CSP = /<meta http-equiv="content-security-policy" content="([^"]*)">/;

const rawIndex = await Bun.file(join(ROOT, 'index.html')).text();
const builtPolicy = META_CSP.exec(rawIndex)?.[1] ?? "default-src 'self'";
const index = rawIndex.replace(META_CSP, '');
const indexBodies = { br: brotliCompressSync(index), gzip: gzipSync(index) };
const config = CONFIG_FILE ? await Bun.file(CONFIG_FILE).text() : null;

/** The issuer's origin, when the config names one. */
function issuerOrigin(): string | null {
	if (!config) return null;
	try {
		const issuer: unknown = (JSON.parse(config) as { issuer?: unknown }).issuer;
		return typeof issuer === 'string' ? new URL(issuer).origin : null;
	} catch {
		return null;
	}
}

function policy(): string {
	const origin = issuerOrigin();
	const directives = builtPolicy
		.split(';')
		.map((d) => d.trim())
		.filter(Boolean)
		.map((d) => (origin && d.startsWith('connect-src ') ? `${d} ${origin}` : d));
	return [...directives, "frame-ancestors 'none'"].join('; ');
}

// HSTS leaves out `includeSubDomains`: whether other hosts serve https is for the Gateway that terminates
// TLS to say. The opener policy keeps a page on another origin from holding a handle on this window; the
// workbench's popouts are same-origin and keep theirs.
const SECURITY_HEADERS = {
	'content-security-policy': policy(),
	'x-content-type-options': 'nosniff',
	'referrer-policy': 'no-referrer',
	'strict-transport-security': 'max-age=31536000',
	'cross-origin-opener-policy': 'same-origin',
};

type Encoding = 'br' | 'gzip';
const SUFFIX = { br: '.br', gzip: '.gz' } as const satisfies Record<Encoding, string>;

/** The smallest encoding the request names and does not refuse with `q=0`; `null` sends the file as it is. */
function acceptedEncoding(request: Request): Encoding | null {
	const accepted = new Map(
		(request.headers.get('accept-encoding') ?? '').split(',').map((entry) => {
			const [name = '', ...parameters] = entry.split(';').map((part) => part.trim().toLowerCase());
			const weight = parameters.find((parameter) => parameter.startsWith('q='))?.slice(2);
			return [name, weight === undefined || Number(weight) > 0];
		}),
	);
	if (accepted.get('br')) return 'br';
	return accepted.get('gzip') ? 'gzip' : null;
}

function encodingHeaders(encoding: Encoding | null): Record<string, string> {
	return { vary: 'accept-encoding', ...(encoding ? { 'content-encoding': encoding } : {}) };
}

const server = Bun.serve({
	hostname: '0.0.0.0',
	port: PORT,
	async fetch(request) {
		const { pathname } = new URL(request.url);
		if (pathname === '/readyz') {
			return Response.json(
				{ status: 'ready' },
				{ headers: { ...SECURITY_HEADERS, 'cache-control': 'no-store' } },
			);
		}
		if (pathname === '/api' || pathname.startsWith('/api/')) {
			return Response.json(
				{ detail: `no route serves ${pathname}` },
				{
					status: 404,
					headers: SECURITY_HEADERS,
				},
			);
		}
		if (pathname === '/config.json') {
			if (!config) return new Response('no config', { status: 404, headers: SECURITY_HEADERS });
			return new Response(config, {
				headers: {
					...SECURITY_HEADERS,
					'content-type': 'application/json',
					'cache-control': 'no-store',
				},
			});
		}
		let decoded: string;
		try {
			decoded = decodeURIComponent(pathname);
		} catch {
			return new Response('malformed percent-escape in the path', {
				status: 400,
				headers: SECURITY_HEADERS,
			});
		}
		const path = normalize(join(ROOT, decoded));
		if (path.startsWith(ROOT + '/') && !path.endsWith('/index.html')) {
			const file = Bun.file(path);
			if (await file.exists()) {
				const immutable = pathname.startsWith('/_app/immutable/');
				const accepted = acceptedEncoding(request);
				// A font or an image has no compressed copy.
				const encoding =
					accepted && (await Bun.file(path + SUFFIX[accepted]).exists()) ? accepted : null;
				return new Response(encoding ? Bun.file(path + SUFFIX[encoding]) : file, {
					headers: {
						...SECURITY_HEADERS,
						...encodingHeaders(encoding),
						'content-type': file.type,
						'cache-control': immutable ? 'public, max-age=31536000, immutable' : 'no-cache',
					},
				});
			}
		}
		const encoding = acceptedEncoding(request);
		return new Response(encoding ? indexBodies[encoding] : index, {
			headers: {
				...SECURITY_HEADERS,
				...encodingHeaders(encoding),
				'content-type': 'text/html; charset=utf-8',
				'cache-control': 'no-cache',
			},
		});
	},
});

process.on('SIGTERM', () => {
	void server.stop().then(() => process.exit(0));
});

console.log(JSON.stringify({ level: 'info', message: `console serving ${ROOT} on :${PORT}` }));
