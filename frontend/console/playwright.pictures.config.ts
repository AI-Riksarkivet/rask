import { defineConfig, devices } from '@playwright/test';
import suite from './playwright.config';
import { AUTH_ON_PORT } from './e2e/admin/ports';

// Takes the documentation's pictures (`make docs-pictures`) of the built console, with the servers and mocks of the browser
// suite.

/** What the pages call the console's own address. A name under `localhost` is a secure origin to the browser, which the
 *  sign-in needs; the browser is told which port answers it. */
const HOST = 'lakehouse.localhost';

const servers = [suite.webServer ?? []].flat();

export default defineConfig({
	testDir: './e2e/pictures',
	testMatch: '*.pictures.ts',
	timeout: 60_000,
	fullyParallel: true,
	workers: 4,
	reporter: 'list',
	// Chromium drops its connections when a network interface of the machine comes or goes, which a cluster on it does all
	// the time. The console polls again after 5 s, and a page that never opened is opened again.
	retries: 1,
	expect: { timeout: 15_000 },
	// A server that already runs may serve another build, and its pictures would be of that.
	webServer: servers.map((server) => ({ ...server, reuseExistingServer: false })),
	use: {
		...devices['Desktop Chrome'],
		baseURL: `http://${HOST}`,
		viewport: { width: 1440, height: 900 },
		deviceScaleFactor: 2,
		screenshot: 'only-on-failure',
		colorScheme: 'dark',
		locale: 'en-GB',
		timezoneId: 'UTC',
		contextOptions: { reducedMotion: 'reduce' },
		launchOptions: {
			args: [
				`--host-resolver-rules=MAP ${HOST}:80 127.0.0.1:${AUTH_ON_PORT}`,
				// Drawing only the changed part of a tile again leaves a few pixels that differ from run to run.
				'--disable-partial-raster',
			],
		},
	},
});
