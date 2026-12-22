import { defineConfig, devices } from '@playwright/test';
import {
	AUTH_OFF,
	AUTH_OFF_PORT,
	AUTH_ON,
	AUTH_ON_PORT,
	MOCK_CATALOG_PORT,
	MOCK_OIDC_PORT,
} from './e2e/ports';
import {
	AUTH_ON as ADMIN,
	AUTH_ON_PORT as ADMIN_PORT,
	MOCK_CATALOG as ADMIN_CATALOG,
	MOCK_CATALOG_PORT as ADMIN_CATALOG_PORT,
} from './e2e/admin/ports';

// The specs run against the built app (`test:e2e` builds it), served by `serve.ts` behind `e2e/edge.ts`,
// which routes `/api/*` to seed-driven mocks.
//
// The one build is served at three origins, because each family of specs seeds its own mocks: one with
// sign-in off, and two (`estate` and `admin`) that sign in with the real PKCE round trip against
// `e2e/mock-oidc.ts`.
const CONFIG = './e2e/console-config.json';
const edge = 'bun e2e/edge.ts';

export default defineConfig({
	testDir: './e2e',
	timeout: 30_000,
	fullyParallel: true,
	workers: process.env.CI ? 2 : 8,
	forbidOnly: !!process.env.CI,
	retries: process.env.CI ? 1 : 0,
	reporter: process.env.CI ? 'github' : 'list',
	use: { baseURL: AUTH_OFF, trace: 'on-first-retry' },
	webServer: [
		{
			command: edge,
			port: AUTH_OFF_PORT,
			reuseExistingServer: !process.env.CI,
			timeout: 60_000,
			env: {
				PORT: String(AUTH_OFF_PORT),
				CONSOLE_CONFIG_FILE: './e2e/console-config.off.json',
				CATALOG_API: ADMIN_CATALOG,
			},
		},
		{
			command: edge,
			port: AUTH_ON_PORT,
			reuseExistingServer: !process.env.CI,
			timeout: 60_000,
			env: {
				PORT: String(AUTH_ON_PORT),
				CONSOLE_CONFIG_FILE: CONFIG,
				OIDC_MOCK: `http://localhost:${MOCK_OIDC_PORT}`,
				CATALOG_API: `http://localhost:${MOCK_CATALOG_PORT}`,
			},
		},
		{
			command: edge,
			port: ADMIN_PORT,
			reuseExistingServer: !process.env.CI,
			timeout: 60_000,
			env: {
				PORT: String(ADMIN_PORT),
				CONSOLE_CONFIG_FILE: CONFIG,
				OIDC_MOCK: `http://localhost:${MOCK_OIDC_PORT}`,
				CATALOG_API: ADMIN_CATALOG,
			},
		},
		{ command: 'bun e2e/mock-oidc.ts', port: MOCK_OIDC_PORT, reuseExistingServer: !process.env.CI },
		{
			command: 'bun e2e/mock-catalog.ts',
			port: MOCK_CATALOG_PORT,
			reuseExistingServer: !process.env.CI,
		},
		{
			command: 'bun e2e/admin/mock-catalog.ts',
			port: ADMIN_CATALOG_PORT,
			reuseExistingServer: !process.env.CI,
		},
	],
	projects: [
		{
			name: 'auth-off',
			testMatch: [
				/\/e2e\/[^/]+\.spec\.ts$/,
				/\/e2e\/catalog\/.*\.spec\.ts$/,
				/\/e2e\/workbench\/.*\.spec\.ts$/,
			],
			use: { ...devices['Desktop Chrome'], baseURL: AUTH_OFF },
		},
		{
			name: 'estate',
			testMatch: /\/e2e\/(projects|settings|activity|home)\/.*\.spec\.ts$/,
			use: { ...devices['Desktop Chrome'], baseURL: AUTH_ON },
		},
		{
			name: 'admin',
			testMatch: /\/e2e\/admin\/.*\.spec\.ts$/,
			use: { ...devices['Desktop Chrome'], baseURL: ADMIN },
		},
	],
});
