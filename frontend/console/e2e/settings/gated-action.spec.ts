import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { seed as seedFor } from '../mock-client';

// What a reader may not do is shown disabled with the reason and is not hidden: a row of the sidebar, a button, and a page
// opened by its address.

let token: string;

const seed = (page: Page, routes: Record<string, unknown>): Promise<void> =>
	seedFor(page, token, routes);

const nav = (page: Page) => page.getByRole('navigation', { name: 'Pages' });

const NON_ADMIN = { ...ME_ADMIN, estate_admin: false, can_create_project: false, projects: [] };

test.beforeEach(async ({ context }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
});

test('the sidebar: an admin gets a live Users & roles, a non-admin gets it DISABLED', async ({
	page,
}) => {
	await seed(page, { 'GET /management/v1/me': ME_ADMIN });
	await page.goto('/projects');
	await expect(nav(page).getByRole('link', { name: 'Users & roles', exact: true })).toHaveAttribute(
		'href',
		'/settings/access',
	);
	await expect(
		nav(page).locator('[aria-disabled="true"]', { hasText: 'Users & roles' }),
	).toHaveCount(0);

	await seed(page, { 'GET /management/v1/me': NON_ADMIN });
	await page.goto('/projects');
	const denied = nav(page).locator('[aria-disabled="true"]', { hasText: 'Users & roles' });
	await expect(denied).toBeVisible();
	await expect(nav(page).getByRole('link', { name: 'Users & roles', exact: true })).toHaveCount(0);
	await expect(nav(page).getByRole('button', { name: 'Users & roles', exact: true })).toHaveCount(
		0,
	);
	await expect(denied).toHaveAccessibleDescription('Only estate admins can open this.');
});

test('the disabled entry goes nowhere — shown, but not opened into', async ({ page }) => {
	await seed(page, { 'GET /management/v1/me': NON_ADMIN });
	await page.goto('/projects');
	const denied = nav(page).locator('[aria-disabled="true"]', { hasText: 'Users & roles' });
	await denied.click({ force: true });
	await expect(page).toHaveURL(/\/projects$/);
	await expect(page.locator('a[href^="/settings"]')).toHaveCount(0);
});

test('the gallery: New project is SHOWN disabled to a non-admin, and does not fire', async ({
	page,
}) => {
	await seed(page, { 'GET /management/v1/me': NON_ADMIN });
	await page.goto('/projects');

	const gate = page.locator('[data-slot="gated-action"]');
	const button = gate.getByRole('button', { name: /New project/ });
	await expect(button).toBeVisible();
	await expect(button).toHaveAttribute('aria-disabled', 'true');
	await expect(button).toHaveAccessibleDescription('needs estate-admin access');
	// The focus opens the tooltip, so the reason can be read with the keyboard.
	await button.focus();
	await expect(page.getByRole('status').filter({ hasText: 'New project — needs' })).toBeVisible();

	// `force`, because CSS keeps the pointer off the button. The click itself must do nothing either.
	await button.click({ force: true });
	await expect(page.getByRole('dialog')).toHaveCount(0);
});

test('the gallery: an ADMIN gets the same button, live', async ({ page }) => {
	await seed(page, { 'GET /management/v1/me': ME_ADMIN });
	await page.goto('/projects');
	await expect(page.locator('[data-slot="gated-action"]')).toHaveCount(0);
	await page.getByRole('button', { name: /New project/ }).click();
	await expect(page.getByRole('dialog')).toBeVisible();
});

test('the route: a non-admin is refused /settings/access WITH the reason, not a 404', async ({
	page,
}) => {
	// Anyone can type the address, so the page refuses as well. It names the relation that the reader needs.
	await seed(page, { 'GET /management/v1/me': NON_ADMIN });
	await page.goto('/settings/access');
	await expect(page.getByText('HTTP 403', { exact: true })).toBeVisible();
	await expect(page.getByText('owner on the estate root', { exact: false })).toBeVisible();
	for (const [path, area] of [
		['/settings/access', 'Users & roles'],
		['/admin/events', 'Events'],
	] as const) {
		await page.goto(path);
		const heading = `You don’t have access to ${area}`;
		await expect(page.getByRole('heading', { level: 1 })).toHaveText(heading);
		await expect(page).toHaveTitle(`${heading} · rask`);
	}
});

test('an UNRESOLVED identity is refused /settings/access for a different reason than a non-admin', async ({
	page,
}) => {
	// The status is 403 here too, so only the message says that no grant is missing.
	await seed(page, {
		'GET /management/v1/me': { status: 503, body: { detail: 'catalog unavailable' } },
	});
	await page.goto('/settings/access');
	await expect(page.getByText('HTTP 403', { exact: true })).toBeVisible();
	await expect(page.getByText('could not be confirmed', { exact: false })).toBeVisible();
	await expect(page.getByText('owner on the estate root', { exact: false })).toHaveCount(0);
});
