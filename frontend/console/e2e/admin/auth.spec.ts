import { test, expect } from '@playwright/test';
import { issuerBehaviour, mockMe, SESSION_NAME, signIn, TOKEN, withoutEndSession } from './session';

// Signing in, renewing the session and signing out, against the mock issuer.

test('signed-out: a page visit goes to the issuer with PKCE, and back to the console callback', async ({
	page,
	baseURL,
}) => {
	await page.goto('/admin/events');
	await expect(page.getByRole('heading', { name: 'Mock IdP login' })).toBeVisible();
	const authorize = new URL(page.url());
	expect(authorize.pathname).toBe('/oidc/auth');
	expect(authorize.searchParams.get('response_type')).toBe('code');
	expect(authorize.searchParams.get('client_id')).toBe('rask-console');
	expect(authorize.searchParams.get('code_challenge_method')).toBe('S256');
	expect(authorize.searchParams.get('code_challenge')).toBeTruthy();
	expect(authorize.searchParams.get('redirect_uri')).toBe(`${baseURL}/auth/callback`);
});

test('signed-in: the shared nav-user shows the session identity when auth is enabled', async ({
	context,
	page,
}) => {
	await signIn(context);
	await mockMe(page);
	await page.goto('/admin/events');
	await expect(page.getByRole('heading', { name: 'Events', exact: true })).toBeVisible();
	await expect(page).toHaveURL(/\/admin\/events$/);
	await page.getByRole('button', { name: 'Account' }).click();
	await expect(page.getByText(SESSION_NAME)).toBeVisible();
});

test('Back from the page that a sign-in opened leaves the console, and signs nobody in again', async ({
	context,
	page,
}) => {
	await signIn(context);
	await mockMe(page);
	const before = '/oidc/.well-known/openid-configuration';
	await page.goto(before);
	await page.goto('/projects/acme/members');
	await expect(page.getByRole('heading', { name: 'Members', level: 1 })).toBeVisible();
	await page.goBack();
	await expect(page).toHaveURL(before);
});

test('signed-in: the console API calls carry the issued token as their bearer', async ({
	context,
	page,
}) => {
	await signIn(context, { token: 'e2e-token:admin:bearer-check' });
	const me = page.waitForRequest('**/api/catalog/management/v1/me');
	await page.goto('/projects/acme/tables');
	expect((await me).headers()['authorization']).toBe('Bearer e2e-token:admin:bearer-check');
});

test('sign-out ends the issuer session with the id token as its hint', async ({
	context,
	page,
	baseURL,
}) => {
	await signIn(context);
	await mockMe(page);
	await page.goto('/admin/events');
	await expect(page.getByRole('heading', { name: 'Events', exact: true })).toBeVisible();

	await page.getByRole('button', { name: 'Account' }).click();
	await page.getByRole('menuitem', { name: 'Sign out' }).click();

	await expect(page.getByRole('heading', { name: 'Mock IdP signed out' })).toBeVisible();
	const endSession = new URL(page.url());
	expect(endSession.pathname).toBe('/oidc/logout');
	expect(endSession.searchParams.get('id_token_hint')).toMatch(/^[\w-]+\.[\w-]+\.$/);
	expect(endSession.searchParams.get('post_logout_redirect_uri')).toBe(`${baseURL}/`);
});

test('sign-out without an issuer end-session endpoint makes the next sign-in re-authenticate', async ({
	context,
	page,
}) => {
	await signIn(context);
	await withoutEndSession(context);
	await mockMe(page);
	await page.goto('/admin/events');
	await expect(page.getByRole('heading', { name: 'Events', exact: true })).toBeVisible();

	await page.getByRole('button', { name: 'Account' }).click();
	await page.getByRole('menuitem', { name: 'Sign out' }).click();

	// The issuer still has its session. Without `prompt=login` it would sign the person in again at once.
	await expect(page.getByRole('heading', { name: 'Mock IdP login' })).toBeVisible();
	const authorize = new URL(page.url());
	expect(authorize.pathname).toBe('/oidc/auth');
	expect(authorize.searchParams.get('prompt')).toBe('login');
});

test('the account menu opens on its first item, and Sign out is a menu item beneath it', async ({
	context,
	page,
}) => {
	await signIn(context);
	await mockMe(page);
	await page.goto('/admin/events');
	await expect(page.getByRole('heading', { name: 'Events', exact: true })).toBeVisible();
	await page.getByRole('button', { name: 'Account' }).press('Enter');
	const signOut = page.getByRole('menuitem', { name: 'Sign out' });
	await expect(signOut).toBeVisible();
	await expect(page.getByRole('menuitem').first()).toBeFocused();
	await expect(signOut).not.toBeFocused();
});

test('an address that names no page says so with a way home, and a link to /auth/logout ends nobody’s session', async ({
	context,
	page,
	baseURL,
}) => {
	await signIn(context);
	await mockMe(page);
	const ended: string[] = [];
	page.on('request', (request) => {
		if (new URL(request.url()).pathname === '/oidc/logout') ended.push(request.url());
	});

	// If this path signed a person out, a link on any other site could do it.
	await page.goto('/auth/logout');

	await expect(page.getByRole('heading', { level: 1 })).toHaveText('Page not found');
	await expect(
		page.getByText('Nothing in the console has the address /auth/logout.'),
	).toBeVisible();
	await expect(page).toHaveURL(`${baseURL}/auth/logout`);
	expect(ended).toEqual([]);
	await page.getByRole('link', { name: 'Back to home' }).click();
	await expect(page).toHaveURL(`${baseURL}/`);
	await page.goto('/admin/events');
	await expect(page.getByRole('heading', { name: 'Events', exact: true })).toBeVisible();
});

const isRefresh = (request: { url(): string; postData(): string | null }): boolean =>
	request.url().endsWith('/oidc/token') &&
	(request.postData() ?? '').includes('grant_type=refresh_token');

test('a token about to expire is renewed without leaving the page, and what was typed stays', async ({
	context,
	page,
}) => {
	await signIn(context);
	// The session is renewed 60 s before the token expires, so two seconds from now.
	await issuerBehaviour(context, { expiresIn: 62, renewedToken: 'e2e-token:admin:renewed' });
	await mockMe(page);
	const authorizations: string[] = [];
	page.on('request', (request) => {
		if (new URL(request.url()).pathname === '/oidc/auth') authorizations.push(request.url());
	});
	const renewal = page.waitForResponse((response) => isRefresh(response.request()));
	await page.goto('/projects/acme/namespaces');
	await page.getByRole('button', { name: 'New namespace' }).click();
	const typed = page.getByRole('dialog').getByRole('textbox', { name: 'Name' });
	await typed.fill('half-typed');

	await renewal;
	// The page reads the commit feed regularly by itself. The next read must use the new token.
	const next = await page.waitForRequest((request) =>
		request.url().includes('/api/catalog/management/v1/commit-events'),
	);
	expect(next.headers()['authorization']).toBe('Bearer e2e-token:admin:renewed');
	await expect(typed).toHaveValue('half-typed');
	await expect(page.getByRole('alert').filter({ hasText: 'Your sign-in has ended' })).toHaveCount(
		0,
	);
	// The renewal did not send the browser to the issuer.
	expect(authorizations).toHaveLength(1);
});

test('a door that answers 401 has the session renewed once, and is asked again', async ({
	context,
	page,
}) => {
	// The mock catalog does not know this token and answers 401.
	await signIn(context, { token: 'e2e-token:revoked' });
	await issuerBehaviour(context, { renewedToken: TOKEN.admin });
	const renewals: string[] = [];
	page.on('request', (request) => {
		if (isRefresh(request)) renewals.push(request.url());
	});

	await page.goto('/admin/events');

	await expect(page.getByRole('heading', { name: 'Events', exact: true })).toBeVisible();
	await page.waitForLoadState('networkidle');
	expect(renewals).toHaveLength(1);
});

test('a door that refuses the renewed token too costs the issuer one exchange, not one for every read', async ({
	context,
	page,
}) => {
	await signIn(context, { token: 'e2e-token:revoked' });
	await issuerBehaviour(context, { renewedToken: 'e2e-token:revoked-again' });
	const renewals: string[] = [];
	page.on('request', (request) => {
		if (isRefresh(request)) renewals.push(request.url());
	});

	await page.goto('/projects/acme/warehouses');
	await page.waitForLoadState('networkidle');
	// Another read is refused, now with the renewed token.
	await page.route('**/api/catalog/v1/namespace/**', (route) =>
		route.fulfill({ status: 401, json: { detail: 'not authenticated' } }),
	);
	const refusedAgain = page.waitForResponse('**/api/catalog/v1/namespace/**');
	await page.getByRole('tab', { name: 'namespaces' }).click();
	expect((await refusedAgain).status()).toBe(401);
	// Once the page shows this, any renewal for that 401 has already been sent.
	await expect(
		page.getByText('the warehouse acme namespaces read answered HTTP 401'),
	).toBeVisible();

	expect(renewals).toHaveLength(1);
});

test('an ended session asks the issuer nothing more, whatever the page reads next', async ({
	context,
	page,
}) => {
	await signIn(context, { token: 'e2e-token:revoked' });
	await issuerBehaviour(context, { refuseRefresh: true });
	const renewals: string[] = [];
	page.on('request', (request) => {
		if (isRefresh(request)) renewals.push(request.url());
	});

	await page.goto('/projects/acme/warehouses');
	await expect(page.getByRole('alert').filter({ hasText: 'Your sign-in has ended' })).toBeVisible();
	// Another read is refused.
	await page.route('**/api/catalog/v1/namespace/**', (route) =>
		route.fulfill({ status: 401, json: { detail: 'not authenticated' } }),
	);
	const refusedAgain = page.waitForResponse('**/api/catalog/v1/namespace/**');
	await page.getByRole('tab', { name: 'namespaces' }).click();
	expect((await refusedAgain).status()).toBe(401);
	// Once the page shows this, any renewal for that 401 has already been sent.
	await expect(
		page.getByText('the warehouse acme namespaces read answered HTTP 401'),
	).toBeVisible();

	expect(renewals).toHaveLength(1);
});

test('a session that cannot be renewed says so and keeps the page until the person signs in again', async ({
	context,
	page,
}) => {
	await signIn(context);
	await issuerBehaviour(context, { expiresIn: 3, refuseRefresh: true });
	await mockMe(page);
	await page.goto('/projects/acme/namespaces');
	await page.getByRole('button', { name: 'New namespace' }).click();
	const typed = page.getByRole('dialog').getByRole('textbox', { name: 'Name' });
	await typed.fill('half-typed');

	const ended = page.getByRole('alert').filter({ hasText: 'Your sign-in has ended' });
	await expect(ended.first()).toBeVisible();
	// The dialog has a copy of the notice for the keyboard. Only the floating one is read out.
	await expect(page.getByRole('dialog').getByTestId('session-ended')).toBeVisible();
	await expect(ended).toHaveCount(1);
	await expect(typed).toHaveValue('half-typed');
	await expect(page).toHaveURL(/\/projects\/acme\/namespaces$/);

	await context.clearCookies({ name: 'mock_oidc_expires_in' });
	await context.clearCookies({ name: 'mock_oidc_refuse_refresh' });
	// The dialog keeps the focus inside itself, so Tab can only reach the copy of the notice in it.
	await typed.focus();
	const signInAgain = page.getByRole('dialog').getByRole('button', { name: 'Sign in again' });
	for (
		let tab = 0;
		tab < 20 && !(await signInAgain.evaluate((el) => el === document.activeElement));
		tab += 1
	)
		await page.keyboard.press('Tab');
	await expect(signInAgain).toBeFocused();
	await page.keyboard.press('Enter');
	await expect(page).toHaveURL(/\/projects\/acme\/namespaces$/);
	await expect(page.getByRole('heading', { name: 'Namespaces', exact: true })).toBeVisible();
	await expect(ended).toHaveCount(0);
});

test('a popover open when the session ends gets no copy of the notice: only a modal traps the keyboard', async ({
	context,
	page,
}) => {
	await signIn(context);
	await issuerBehaviour(context, { expiresIn: 3, refuseRefresh: true });
	await mockMe(page);
	await page.goto('/projects/acme/tables');
	await page.getByRole('button', { name: 'Activity' }).click();
	const bell = page.getByRole('dialog', { name: 'Activity' });
	await expect(bell).toBeVisible();
	await expect(page.getByTestId('session-ended').first()).toBeVisible();
	await expect(bell.getByTestId('session-ended')).toHaveCount(0);
});

test('a sign-in the issuer refuses says why without the console’s frame, and Try again opens the page asked for', async ({
	context,
	page,
}) => {
	await signIn(context);
	await issuerBehaviour(context, { error: 'access_denied' });
	const exchanges: string[] = [];
	page.on('request', (request) => {
		if (request.url().endsWith('/oidc/token')) exchanges.push(request.url());
	});

	await page.goto('/projects/acme/tables');

	await expect(page.getByRole('heading', { name: 'Sign-in did not complete' })).toBeVisible();
	await expect(page.getByText('the issuer answered access_denied')).toBeVisible();
	await expect(page.getByRole('navigation')).toHaveCount(0);
	expect(exchanges).toEqual([]);

	await context.clearCookies({ name: 'mock_oidc_error' });
	await page.getByRole('link', { name: 'Try again' }).click();
	await expect(page).toHaveURL('/projects/acme/tables');
	await expect(page.getByRole('navigation', { name: 'Pages' })).toBeVisible();
});
