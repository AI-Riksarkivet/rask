import { defineConfig, devices } from '@playwright/test';

// Runs the console of an installed lakehouse in a browser, with its own sign-in, catalog and permissions, and nothing
// mocked. `scripts/e2e_stack.sh` installs the lakehouse, forwards its Services to the ports below and starts this.

/** Where the development Dex sends a browser back to after a sign-in. */
const ORIGIN = 'http://localhost:5173';

export default defineConfig({
	testDir: './e2e/live',
	testMatch: '*.live.ts',
	timeout: 120_000,
	forbidOnly: !!process.env.CI,
	reporter: process.env.CI ? 'github' : 'list',
	expect: { timeout: 20_000 },
	webServer: {
		command: 'bun e2e/edge.ts',
		url: `${ORIGIN}/readyz`,
		reuseExistingServer: false,
		env: {
			PORT: new URL(ORIGIN).port,
			CATALOG_API: 'http://127.0.0.1:2333',
			CONSOLE: 'http://127.0.0.1:3000',
		},
	},
	use: {
		...devices['Desktop Chrome'],
		baseURL: ORIGIN,
		screenshot: 'only-on-failure',
		// The issuer's address is a name that only the cluster knows.
		launchOptions: { args: ['--host-resolver-rules=MAP rask-dex 127.0.0.1'] },
	},
});
