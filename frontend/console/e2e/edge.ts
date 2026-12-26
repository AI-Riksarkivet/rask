// Stands in for the platform's Gateway in the browser tests: one origin that sends `/api/catalog` and `/oidc` to the mocks
// and everything else to `serve.ts`, the server that the image ships. It uses `Bun.serve`, because a Node HTTP proxy is
// not reliable on Bun's `node:http`.
//
//   PORT                 the origin the browser uses; `serve.ts` listens on PORT + 1000
//   CONSOLE              a console that already runs, in place of that `serve.ts`
//   CATALOG_API          the mock catalog, or an installed one
//   OIDC_MOCK            the mock issuer, which reads this origin's host from `x-forwarded-host`
//   CONSOLE_CONFIG_FILE  passed on to `serve.ts`; without it `/config.json` is a 404 and the console does not start

const PORT = Number(process.env.PORT);
const INNER = PORT + 1000;

const env = process.env;
// The prefix is removed before the request is sent on.
const routes: { prefix: string; target: string | undefined }[] = [
	{ prefix: '/api/catalog', target: env.CATALOG_API },
	{ prefix: '/oidc', target: env.OIDC_MOCK },
];

/** Starts `serve.ts`, and answers its address once it serves. */
async function serveHere(): Promise<string> {
	const inner = Bun.spawn(['bun', 'serve.ts'], {
		cwd: new URL('..', import.meta.url).pathname,
		env: { ...process.env, PORT: String(INNER) },
		stdout: 'inherit',
		stderr: 'inherit',
	});
	// Otherwise `serve.ts` would keep its port after a stopped run, and the next run could not start.
	process.on('exit', () => inner.kill());
	for (const signal of ['SIGTERM', 'SIGINT', 'SIGHUP'] as const) {
		process.on(signal, () => {
			inner.kill();
			process.exit(0);
		});
	}
	const address = `http://127.0.0.1:${INNER}`;
	for (let tries = 0; tries <= 100; tries++) {
		const up = await fetch(`${address}/`).then(
			(r) => r.ok,
			() => false,
		);
		if (up) return address;
		await Bun.sleep(50);
	}
	throw new Error('serve.ts did not start');
}
const served = env.CONSOLE ?? (await serveHere());

/** What describes the connection to the upstream and not the answer. */
const DROPPED = ['transfer-encoding', 'connection'];

Bun.serve({
	port: PORT,
	// In seconds. An installed catalog may take longer to answer than the 10 that Bun allows by default.
	idleTimeout: 120,
	async fetch(req) {
		const url = new URL(req.url);
		const match = routes.find(
			(r) => r.target && (url.pathname === r.prefix || url.pathname.startsWith(`${r.prefix}/`)),
		);
		const path = match ? url.pathname.slice(match.prefix.length) || '/' : url.pathname;
		const base = match ? match.target! : served;
		const headers = new Headers(req.headers);
		headers.set('x-forwarded-host', url.host);
		headers.delete('host');
		let upstream: Response;
		try {
			upstream = await fetch(`${base}${path}${url.search}`, {
				method: req.method,
				headers,
				body: req.method === 'GET' || req.method === 'HEAD' ? undefined : await req.arrayBuffer(),
				redirect: 'manual',
				// The browser gets the bytes as `serve.ts` compressed them.
				decompress: false,
			});
		} catch (err) {
			return Response.json({ detail: `upstream unreachable: ${String(err)}` }, { status: 502 });
		}
		const out = new Headers(upstream.headers);
		for (const name of DROPPED) out.delete(name);
		return new Response(upstream.body, { status: upstream.status, headers: out });
	},
});

console.log(`e2e edge on :${PORT} (console on ${served})`);
