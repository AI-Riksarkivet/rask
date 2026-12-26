import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { seed as seedFor } from '../mock-client';

// The page with all projects. It joins the reader's memberships from `/management/v1/me` with the listing of all projects,
// and must show the memberships when the listing fails.

let token: string;

const seed = (page: Page, routes: Record<string, unknown>): Promise<void> =>
	seedFor(page, token, routes);

const ME_ADMIN_WITH_MEMBERSHIPS = {
	...ME_ADMIN,
	projects: [
		{ project: 'acme', role: 'admin' as const },
		{ project: 'beta', role: 'member' as const },
	],
};

test.beforeEach(async ({ context }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
});

test('while the listing of projects fails, a person still sees the projects they are a member of', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': ME_ADMIN_WITH_MEMBERSHIPS,
		'GET /management/v1/projects': { status: 503, body: { detail: 'catalog unavailable' } },
	});
	await page.goto('/projects');
	await expect(page.getByTestId('projects-failed')).toContainText(
		'The projects listing did not answer: the catalog is unavailable (HTTP 503). The projects shown may not be all you can reach.',
	);
	// Only the listing knows the number of warehouses.
	const acme = page.locator('a[href="/projects/acme"]');
	await expect(acme).toContainText('acme');
	await expect(acme).toContainText('Admin');
	await expect(acme).not.toContainText('warehouse');
	const beta = page.locator('a[href="/projects/beta"]');
	await expect(beta).toContainText('beta');
	await expect(beta).toContainText('Member');
});

test('the projects a person is a member of are shown beside those the estate lists', async ({
	page,
}) => {
	// One project is in both lists, one only in the listing and one only in the memberships.
	await seed(page, {
		'GET /management/v1/me': ME_ADMIN_WITH_MEMBERSHIPS,
		'GET /management/v1/projects': {
			projects: [
				{
					project: 'acme',
					warehouses: [
						{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' },
						{ id: 'acme-gold', bucket: 'acme-gold-bucket', status: 'active' },
					],
					admins: [],
				},
				{ project: 'someone-elses', warehouses: [], admins: [] },
			],
		},
	});
	await page.goto('/projects');
	const acme = page.locator('a[href="/projects/acme"]');
	await expect(acme).toHaveCount(1);
	await expect(acme).toContainText('Admin');
	await expect(acme).toContainText('2 warehouses');
	// Only in the listing, so without a role.
	const listed = page.locator('a[href="/projects/someone-elses"]');
	await expect(listed).toHaveCount(1);
	await expect(listed).not.toContainText(/admin|member/i);
	// Only in the memberships.
	const beta = page.locator('a[href="/projects/beta"]');
	await expect(beta).toHaveCount(1);
	await expect(beta).toContainText('Member');
});

test('a slow estate listing does not hold the navigation: the page shows, its cards load', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': ME_ADMIN,
		'GET /management/v1/projects': {
			projects: [
				{
					project: 'acme',
					warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
					admins: [],
				},
			],
		},
	});
	// The listing answers only when the test lets it. It is held from the first page on, because the project switcher in the
	// sidebar reads the same listing.
	let answer: () => void = () => {};
	const answered = new Promise<void>((resolve) => (answer = resolve));
	await page.route('**/api/catalog/management/v1/projects', async (route) => {
		await answered;
		await route.continue();
	});
	await page.goto('/settings/access');
	await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
	await page.getByTestId('project-switcher').click();
	await page.getByRole('menuitem', { name: 'All projects' }).click();
	// The page opens before the listing has answered.
	await expect(page.getByRole('heading', { name: 'Projects', exact: true })).toBeVisible();
	await expect(page).toHaveURL(/\/projects$/);
	await expect(page.getByTestId('gallery-loading')).toBeVisible();
	answer();
	await expect(page.locator('main a[href="/projects/acme"]')).toContainText('1 warehouse');
	await expect(page.getByTestId('gallery-loading')).toHaveCount(0);
});
