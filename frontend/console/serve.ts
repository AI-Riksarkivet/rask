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
 *  - On SIGTERM it stops accepting, answers the requests in flight (`server.stop()` with no argument
 *    waits for them) and exits 0.
 */
import { join, normalize } from 'node:path';

const ROOT = join(import.meta.dir, 'build');
const PORT = Number(process.env.PORT ?? 3000);
const CONFIG_FILE = process.env.CONSOLE_CONFIG_FILE ?? '';

const META_CSP = /<meta http-equiv="content-security-policy" content="([^"]*)">/;

const rawIndex = await Bun.file(join(ROOT, 'index.html')).text();
const builtPolicy = META_CSP.exec(rawIndex)?.[1] ?? "default-src 'self'";
const index = rawIndex.replace(META_CSP, '');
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

function page(body: string, contentType: string, cache: string): Response {
	return new Response(body, {
		headers: { ...SECURITY_HEADERS, 'content-type': contentType, 'cache-control': cache },
	});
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
			return page(config, 'application/json', 'no-store');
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
				return new Response(file, {
					headers: {
						...SECURITY_HEADERS,
						'cache-control': immutable ? 'public, max-age=31536000, immutable' : 'no-cache',
					},
				});
			}
		}
		return page(index, 'text/html; charset=utf-8', 'no-cache');
	},
});

process.on('SIGTERM', () => {
	void server.stop().then(() => process.exit(0));
});

console.log(`console serving ${ROOT} on :${PORT}`);
