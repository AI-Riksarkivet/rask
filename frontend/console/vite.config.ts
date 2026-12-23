import adapter from '@sveltejs/adapter-static';
import { sveltekit } from '@sveltejs/kit/vite';
import { vitePreprocess } from '@sveltejs/vite-plugin-svelte';
import tailwindcss from '@tailwindcss/vite';
import { uiKit } from '@ui-kit/core/vite';
import { readFileSync } from 'node:fs';
import type { ServerResponse } from 'node:http';
import { fileURLToPath } from 'node:url';
import { defineConfig, type Connect, type Plugin, type ProxyOptions } from 'vite';
import { APPEARANCE } from './src/lib/appearance-options.ts';

// The dev server's `/config.json` when `CONSOLE_CONFIG_FILE` is unset. The preview server reads
// `CONSOLE_CONFIG_FILE` alone, as the image does.
const DEV_CONFIG = fileURLToPath(new URL('./dev/config.json', import.meta.url));

/** The issuer's origin, when the config names an absolute issuer. */
function issuerOrigin(file: string): string | null {
	try {
		const issuer: unknown = (JSON.parse(readFileSync(file, 'utf8')) as { issuer?: unknown }).issuer;
		return typeof issuer === 'string' && URL.canParse(issuer) ? new URL(issuer).origin : null;
	} catch {
		return null;
	}
}

/** `policy` with `origin` added to its `connect-src`. */
function allowConnect(policy: string, origin: string): string {
	return policy
		.split(';')
		.map((d) => d.trim())
		.filter(Boolean)
		.map((d) => (d.startsWith('connect-src ') ? `${d} ${origin}` : d))
		.join('; ');
}

function consoleConfig(): Plugin {
	const serveFrom =
		(file: string | undefined): Connect.NextHandleFunction =>
		(req, res, next) => {
			if (req.url !== '/config.json' || !file) return next();
			res.setHeader('content-type', 'application/json');
			res.setHeader('cache-control', 'no-store');
			res.end(readFileSync(file));
		};
	// Under `vite dev` SvelteKit (3.1.1) sends `csp` as a response header, whose `connect-src 'self'`
	// would block the discovery and token requests to a cross-origin issuer.
	const allowIssuer =
		(file: string): Connect.NextHandleFunction =>
		(_req, res, next) => {
			const origin = issuerOrigin(file);
			if (!origin) return next();
			const setHeader = res.setHeader.bind(res);
			res.setHeader = (name: string, value: number | string | readonly string[]): ServerResponse =>
				setHeader(
					name,
					name.toLowerCase() === 'content-security-policy' && typeof value === 'string'
						? allowConnect(value, origin)
						: value,
				);
			next();
		};
	return {
		name: 'console-config',
		configureServer: (server) => {
			const file = process.env.CONSOLE_CONFIG_FILE || DEV_CONFIG;
			server.middlewares.use(serveFrom(file));
			server.middlewares.use(allowIssuer(file));
		},
		configurePreviewServer: (server) =>
			void server.middlewares.use(serveFrom(process.env.CONSOLE_CONFIG_FILE)),
	};
}

// The Gateway that `/api/*` is forwarded to. `make dev-k3s` port-forwards the cluster's to :8080, where it
// also serves the dev issuer at `/dex`.
const EDGE = process.env.RASK_EDGE_URL ?? 'http://localhost:8080';
const proxy: Record<string, ProxyOptions> = { '/api': { target: EDGE, changeOrigin: true } };

export default defineConfig({
	plugins: [
		consoleConfig(),
		// Emits `/appearance-boot.js`, which `app.html` loads before the app.
		uiKit(APPEARANCE),
		tailwindcss(),
		sveltekit({
			preprocess: vitePreprocess(),
			compilerOptions: { experimental: { async: true } },
			// `serve.ts` answers `index.html` for an unknown path, and the browser routes it.
			// `precompress` writes the `.br` and `.gz` that `serve.ts` sends to a browser that accepts them.
			adapter: adapter({ fallback: 'index.html', precompress: true }),
			// `hash` admits SvelteKit's inline bootstrap script by its SHA-256. The build writes the policy
			// into a meta tag, and `serve.ts` sends it as a header.
			csp: {
				mode: 'hash',
				directives: {
					'default-src': ['self'],
					'script-src': ['self'],
					// Svelte and Bits UI set inline `style` attributes (positioning, transitions).
					'style-src': ['self', 'unsafe-inline'],
					'img-src': ['self', 'data:', 'blob:'],
					// Sound and film from a table, which the page fetches itself.
					'media-src': ['self', 'blob:'],
					'font-src': ['self', 'data:'],
					'connect-src': ['self'],
					'worker-src': ['self', 'blob:'],
					'object-src': ['none'],
					'base-uri': ['self'],
					'form-action': ['self'],
				},
			},
		}),
	],
	server: { port: 5173, strictPort: true, proxy },
	preview: { port: 4173, strictPort: true, proxy },
});
