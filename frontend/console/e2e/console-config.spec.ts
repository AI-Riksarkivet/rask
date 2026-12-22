import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createServer } from 'node:net';
import { fileURLToPath } from 'node:url';

import { test, expect } from '@playwright/test';

// `serve.ts` and the `/config.json` that the console reads at start. With a config that it cannot use, the console must
// refuse to start: sign-in is off only where the config says `{"signIn": false}`.

for (const { name, answer, why } of [
	{
		name: 'missing',
		answer: { status: 404, body: 'no config' },
		why: '/config.json answered 404',
	},
	{
		name: 'malformed',
		answer: { status: 200, body: '{"issuer": "/oidc"}', contentType: 'application/json' },
		why: '/config.json is malformed',
	},
]) {
	test(`a ${name} /config.json is refused: the console runs nothing and says why`, async ({
		page,
	}) => {
		const catalog: string[] = [];
		page.on('request', (req) => {
			if (new URL(req.url()).pathname.startsWith('/api/')) catalog.push(req.url());
		});
		await page.route('**/config.json', (route) => route.fulfill(answer));

		await page.goto('/');

		await expect(page.getByText(`Sign-in is not configured: ${why}`)).toBeVisible();
		await expect(page.getByText('503')).toBeVisible();
		expect(catalog).toEqual([]);
	});
}

test('the console starts although the network dropped its first request for /config.json', async ({
	page,
}) => {
	let asked = 0;
	await page.route('**/config.json', (route) =>
		asked++ === 0 ? route.abort('internetdisconnected') : route.continue(),
	);

	await page.goto('/');

	await expect(page.getByRole('navigation', { name: 'Pages' })).toBeVisible();
});

test('a malformed percent-escape in the path is a 400, not a server error', async ({ request }) => {
	const res = await request.get('/catalog/%E0%A4%A');
	expect(res.status()).toBe(400);
	const sent = res.headers();
	expect(sent['content-security-policy']).toContain("frame-ancestors 'none'");
	// An error answer carries the security headers too.
	expect([sent['strict-transport-security'], sent['cross-origin-opener-policy']]).toEqual([
		'max-age=31536000',
		'same-origin',
	]);
});

test('the built files are sent compressed as the browser accepts, under the same policy', async ({
	page,
	request,
}) => {
	const answer = await page.goto('/');
	const policy = answer?.headers()['content-security-policy'];
	expect(answer?.headers()['content-encoding']).toBe('br');
	expect(await answer?.text()).not.toContain('http-equiv="content-security-policy"');
	const script = await page
		.locator('link[rel="modulepreload"]')
		.first()
		.evaluate((link: HTMLLinkElement) => link.href);
	const sent = async (url: string, accept: string) => {
		const res = await request.get(url, { headers: { 'accept-encoding': accept } });
		const { 'content-encoding': encoding = null, vary, ...headers } = res.headers();
		return {
			encoding,
			vary,
			type: headers['content-type'],
			samePolicy: headers['content-security-policy'] === policy,
			body: await res.text(),
		};
	};
	for (const url of ['/', script]) {
		const plain = await sent(url, 'identity');
		expect(plain).toMatchObject({ encoding: null, vary: 'accept-encoding', samePolicy: true });
		expect(await sent(url, 'gzip, deflate, br')).toEqual({ ...plain, encoding: 'br' });
		expect(await sent(url, 'gzip, br;q=0')).toEqual({ ...plain, encoding: 'gzip' });
	}
	expect((await sent(script, 'br')).type).toContain('javascript');
});

test('the server answers /readyz as ready, and told to stop it exits cleanly', async () => {
	const probe = createServer().listen(0, '127.0.0.1');
	await once(probe, 'listening');
	const { port } = probe.address() as { port: number };
	probe.close();
	const server = spawn('bun', [fileURLToPath(new URL('../serve.ts', import.meta.url))], {
		cwd: fileURLToPath(new URL('..', import.meta.url)),
		env: { ...process.env, PORT: String(port) },
		stdio: 'ignore',
	});
	try {
		// The readiness probe of the chart reads this path, so it must not answer the app's page.
		await expect
			.poll(() =>
				fetch(`http://127.0.0.1:${port}/readyz`).then(
					async (r) => [r.status, r.headers.get('content-type'), await r.text()],
					() => null,
				),
			)
			.toEqual([200, 'application/json;charset=utf-8', '{"status":"ready"}']);

		server.kill('SIGTERM');
		const [code, signal] = (await once(server, 'exit')) as [number | null, string | null];

		expect({ code, signal }).toEqual({ code: 0, signal: null });
	} finally {
		server.kill('SIGKILL');
	}
});
