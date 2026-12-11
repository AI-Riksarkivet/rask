import { test, expect } from '@playwright/test';

// The auth-OFF preview: its `/config.json` is `{"signIn": false}`, so the console signs nobody in.
// The `/auth/*` pages must still exist and FAIL SAFE (back to the landing, never a 404), and the
// landing must show no auth affordance, the main-menu bar (no estate-admin entries: `me` resolves
// null) and its honest scaffold. The real sign-in round trip runs in the auth-ON previews against
// the mock issuer.

test('/auth/login is a fail-safe no-op back to the landing when sign-in is not configured', async ({
	page,
	baseURL,
}) => {
	// The page EXISTS (not a 404) and, auth-off, goes back to the landing rather than starting a flow
	// against a missing issuer.
	const res = await page.goto('/auth/login');
	expect(res?.status()).toBe(200);
	await expect(page).toHaveURL(`${baseURL}/`);
	// The LAGOM wordmark: two flex spans around the peepo image, so its text computes with a
	// separator space — match loosely, never `exact`.
	await expect(
		page
			.locator('#main-content')
			.getByText(/LA\s*GOM/)
			.first(),
	).toBeVisible();
});

test("the sidebar is every page's one navigation; an anonymous visitor sees the estate rows disabled, with no way in", async ({
	page,
}) => {
	await page.goto('/');
	const nav = page.getByRole('navigation', { name: 'Pages' });
	await expect(nav).toBeVisible();
	await expect(nav.getByRole('link', { name: 'Workbench', exact: true })).toHaveAttribute(
		'href',
		'/workbench',
	);
	// `me` resolves null here, so no project is open: Projects is every reader's to open, and every
	// Estate row is SHOWN disabled with the sign-in reason as its description: neither a link nor a button.
	await expect(nav.getByRole('link', { name: 'Projects', exact: true })).toHaveAttribute(
		'href',
		'/projects',
	);
	for (const name of ['Users & roles', 'Events']) {
		await expect(nav.getByRole('link', { name, exact: true })).toHaveCount(0);
		const row = nav.locator('[aria-disabled="true"]', { hasText: name });
		await expect(row).toBeVisible();
		await expect(row).toHaveAccessibleDescription(/sign in/i);
	}
	await expect(page.locator('a[href^="/admin"], a[href^="/settings"]')).toHaveCount(0);
});

test('the landing opens no project for a reader it cannot identify, and says why', async ({
	page,
}) => {
	await page.goto('/');
	await expect(
		page
			.locator('#main-content')
			.getByText(/LA\s*GOM/)
			.first(),
	).toBeVisible();
	const card = page.getByTestId('no-project');
	await expect(card.getByRole('heading', { name: 'No project yet', level: 1 })).toBeVisible();
	await expect(card).toContainText('cannot tell who you are');
	// authEnabled is false → the sign-in affordance is gated off entirely (no dead login link on an
	// ungoverned stack) — neither a page prompt nor a navbar menu entry.
	await expect(page.getByRole('menuitem', { name: 'Sign out' })).toHaveCount(0);
	await expect(page.getByRole('button', { name: 'Sign in' })).toHaveCount(0);
	await expect(page.getByRole('link', { name: 'Sign in' })).toHaveCount(0);
});
