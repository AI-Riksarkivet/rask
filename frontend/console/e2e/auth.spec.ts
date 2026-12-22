import { test, expect } from '@playwright/test';

// The console with sign-in off (`{"signIn": false}` in `/config.json`). Sign-in itself is tested in
// `admin/auth.spec.ts`.

test('/auth/login is a fail-safe no-op back to the landing when sign-in is not configured', async ({
	page,
	baseURL,
}) => {
	const res = await page.goto('/auth/login');
	expect(res?.status()).toBe(200);
	await expect(page).toHaveURL(`${baseURL}/`);
	// The word LAGOM is two elements with a picture between them, so its text has a space in it.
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
	await expect(nav.getByRole('link', { name: 'Projects', exact: true })).toHaveCount(0);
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
	// With sign-in off, a "Sign in" link would lead nowhere.
	await expect(page.getByRole('menuitem', { name: 'Sign out' })).toHaveCount(0);
	await expect(page.getByRole('button', { name: 'Sign in' })).toHaveCount(0);
	await expect(page.getByRole('link', { name: 'Sign in' })).toHaveCount(0);
});
