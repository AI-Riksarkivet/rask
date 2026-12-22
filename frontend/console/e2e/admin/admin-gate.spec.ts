import { expect, test } from '@playwright/test';
import { ME_ADMIN, ME_MEMBER, mockMe, signIn, TOKEN } from './session';

// The estate's pages, which open only for an estate admin, and the names of pages.

test('a non-estate-admin is refused every admin route, and the sidebar links none of them', async ({
	context,
	page,
}) => {
	await signIn(context, { token: TOKEN.member });
	await mockMe(page, ME_MEMBER);
	await page.goto('/admin/events');
	await expect(
		page.getByRole('heading', { name: 'You don’t have access to Events', level: 1 }),
	).toBeVisible();
	await expect(page.getByRole('heading', { name: 'Events', exact: true })).toHaveCount(0);
	// The reason is printed under the group as well, because a disabled row cannot be reached with the keyboard.
	const nav = page.getByRole('navigation', { name: 'Pages' });
	const reason = 'Only estate admins can open this.';
	const row = nav.locator('[aria-disabled="true"]', { hasText: 'Events' });
	await expect(row).toBeVisible();
	await expect(row).toHaveAccessibleDescription(reason);
	await expect(nav.getByText(reason)).toHaveCount(1);
	await expect(nav.getByText(reason).first()).toBeVisible();
	await expect(nav.locator('a[href^="/admin"]')).toHaveCount(0);
	await expect(nav.getByRole('link', { name: 'Workbench', exact: true })).toBeVisible();
});

test('an estate admin passes the door and gets the Estate rows as links', async ({
	context,
	page,
}) => {
	await signIn(context, { token: TOKEN.admin });
	await mockMe(page, ME_ADMIN);
	await page.goto('/admin/events');
	await expect(page.getByRole('heading', { name: 'Events', exact: true })).toBeVisible();
	const nav = page.getByRole('navigation', { name: 'Pages' });
	await expect(nav.locator('[aria-disabled="true"]')).toHaveCount(0);
	await expect(nav.locator('a[href="/admin/events"]')).toHaveAttribute('data-active', 'true');
});

test('a page has one name across its sidebar row, crumb, h1 and title; a named object is "<path> · <collection> · rask"', async ({
	context,
	page,
}) => {
	await signIn(context, { token: TOKEN.admin });
	await mockMe(page, ME_ADMIN);
	const nav = page.getByRole('navigation', { name: 'Pages' });
	const current = page
		.getByRole('navigation', { name: 'Breadcrumb' })
		.locator('[aria-current="page"]');
	for (const [path, name] of [
		['/projects', 'Projects'],
		['/admin/events', 'Events'],
		['/settings/access', 'Users & roles'],
		['/workbench', 'Workbench'],
	] as const) {
		await page.goto(path);
		await expect(page, path).toHaveTitle(`${name} · rask`);
		// Projects has no row in the sidebar.
		if (path !== '/projects') await expect(nav.locator(`a[href="${path}"]`), path).toHaveText(name);
		await expect(current, path).toHaveText(name);
		await expect(page.getByRole('heading', { level: 1 }), path).toHaveText(name);
	}
	await page.goto('/admin');
	await expect(page).toHaveURL(/\/admin\/events$/);
	await expect(page).toHaveTitle('Events · rask');
	const crumbs = page.getByRole('navigation', { name: 'Breadcrumb' });
	await expect(crumbs.getByText('Estate', { exact: true })).toBeVisible();
	await expect(crumbs.getByRole('link', { name: 'Estate' })).toHaveCount(0);
	for (const [path, title, h1] of [
		['/projects/acme/tables/db1%24t', 'db1 › t · tables · rask', 'db1 › t'],
	] as const) {
		await page.goto(path);
		await expect(page, path).toHaveTitle(title);
		await expect(page.getByRole('heading', { level: 1 }), path).toHaveText(h1);
		await expect(page.getByTestId('catalog-id'), path).toHaveText('db1$t');
		await expect(page.getByRole('button', { name: 'Copy table id' }), path).toBeVisible();
	}
});
