import type { BrowserContext, Page } from '@playwright/test';
import type { Taken } from '../mock-permissions';
import { AUTH_ON, MOCK_CATALOG } from './ports';

// Signs a test in on the origin of the tests in `e2e/admin/`.

/** What each reader's token starts with. The mock catalog answers `GET /management/v1/me` by it. */
export const TOKEN = {
	admin: 'e2e-token:admin',
	member: 'e2e-token:member',
} as const;

const SESSION = {
	sub: 'user:e2e',
	name: 'E2E Admin',
	email: 'e2e@example.com',
};

/** The name in the account menu. */
export const SESSION_NAME = SESSION.name;

export const ME_ADMIN = {
	sub: 'e2e',
	name: 'E2E Admin',
	email: 'e2e@example.com',
	estate_admin: true,
	can_create_project: true,
	projects: [{ project: 'acme', role: 'admin' }],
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

/** Answers `GET /management/v1/me` in the browser, in place of the mock catalog. */
export async function mockMe(page: Page, me: unknown = ME_ADMIN) {
	await page.route('**/api/catalog/management/v1/me', (route) =>
		route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(me) }),
	);
}

/** Takes rights from the reader, in place of what an earlier call took. */
export async function takeRights(page: Page, token: string, taken: Taken): Promise<void> {
	await page.request.post(`${MOCK_CATALOG}/__mock/permissions`, {
		data: { bearer: token, ...taken },
	});
}

/** The mock issuer will answer this browser context with `token`. A test that also calls `mockMe` must name the same
 *  reader in both. */
export async function signIn(
	context: BrowserContext,
	{ token = TOKEN.admin, origin = AUTH_ON }: { token?: string; origin?: string } = {},
) {
	const identity = { token, sub: SESSION.sub, name: SESSION.name, email: SESSION.email };
	await context.addCookies([
		{
			name: 'mock_oidc_identity',
			value: encodeURIComponent(JSON.stringify(identity)),
			url: origin,
		},
	]);
}

/** Sets what the mock issuer does for this browser context: the access token's lifetime in seconds, an error in place of a
 *  code, the access token that a refresh gives, and whether a refresh is refused. */
export async function issuerBehaviour(
	context: BrowserContext,
	behaviour: { expiresIn?: number; error?: string; renewedToken?: string; refuseRefresh?: boolean },
	{ origin = AUTH_ON }: { origin?: string } = {},
) {
	const cookies: Record<string, string | undefined> = {
		mock_oidc_expires_in: behaviour.expiresIn?.toString(),
		mock_oidc_error: behaviour.error,
		mock_oidc_renewed_token: behaviour.renewedToken,
		mock_oidc_refuse_refresh: behaviour.refuseRefresh ? '1' : undefined,
	};
	await context.addCookies(
		Object.entries(cookies).flatMap(([name, value]) =>
			value === undefined ? [] : [{ name, value: encodeURIComponent(value), url: origin }],
		),
	);
}

/** The mock issuer names no `end_session_endpoint` to this context, like a Dex whose sessions are off. */
export async function withoutEndSession(
	context: BrowserContext,
	{ origin = AUTH_ON }: { origin?: string } = {},
) {
	await context.addCookies([{ name: 'mock_oidc_no_end_session', value: '1', url: origin }]);
}
