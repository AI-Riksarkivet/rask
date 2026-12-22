import type { BrowserContext } from '@playwright/test';
import { AUTH_ON } from './ports';

// Signs a test in on the origin of the project and settings pages. The mock catalog there takes no identity from the
// token, so each test seeds its own answer to `GET /management/v1/me`.
export const TOKEN = {
	admin: 'e2e-token:admin',
	member: 'e2e-token:member',
} as const;

/** An estate admin who is a member of no project. */
export const ME_ADMIN = {
	sub: 'alice',
	name: 'Alice',
	email: 'alice@example.com',
	estate_admin: true,
	can_create_project: true,
	projects: [] as Array<{ project: string; role: 'admin' | 'member' }>,
};

/** A reader who is no estate admin. */
export const ME_MEMBER = {
	sub: 'bob',
	name: 'Bob',
	email: 'bob@example.com',
	estate_admin: false,
	can_create_project: false,
	projects: [{ project: 'acme', role: 'member' }],
};

/** The mock issuer will answer this browser context with `token`. The mock catalog keeps its state per token and the tests
 *  run in parallel, so use one per test: `${TOKEN.admin}:${testInfo.testId}`. */
export async function signIn(
	context: BrowserContext,
	{ token = TOKEN.admin, origin = AUTH_ON }: { token?: string; origin?: string } = {},
) {
	const identity = { token, sub: 'user:alice', name: 'Alice', email: 'alice@example.com' };
	await context.addCookies([
		{
			name: 'mock_oidc_identity',
			value: encodeURIComponent(JSON.stringify(identity)),
			url: origin,
		},
	]);
}
