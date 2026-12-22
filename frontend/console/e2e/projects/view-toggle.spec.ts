import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { calls, seed as seedFor } from '../mock-client';

// The Projects page as cards or as a table. The choice is not kept: it sends no request, and a reload shows the cards.

let token: string;

const seed = (page: Page, routes: Record<string, unknown>): Promise<void> =>
	seedFor(page, token, routes);

const ME_WITH_PROJECTS = {
	...ME_ADMIN,
	projects: [
		{ project: 'acme', role: 'admin' as const },
		{ project: 'beta', role: 'member' as const },
	],
};

const ESTATE = [
	{
		project: 'acme',
		warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
		admins: [],
	},
	{ project: 'beta', warehouses: [], admins: [] },
];

const gallery = (page: Page) => page.locator('[data-slot="projects-view-gallery"]');
const table = (page: Page) => page.locator('[data-slot="projects-view-table"]');

test.beforeEach(async ({ context }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
});

test('the toggle switches views, sends nothing, and a reload paints the default', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': ME_WITH_PROJECTS,
		'GET /management/v1/projects': { projects: ESTATE },
	});
	const sent: string[] = [];
	page.on('request', (req) => {
		const path = new URL(req.url()).pathname;
		if (path.startsWith('/api/') && req.method() !== 'GET') sent.push(`${req.method()} ${path}`);
	});
	await page.goto('/projects');

	await expect(gallery(page)).toHaveAttribute('aria-checked', 'true');
	await expect(page.getByRole('table')).toHaveCount(0);
	await expect(page.getByRole('link', { name: 'acme' })).toBeVisible();

	await table(page).click();

	await expect(table(page)).toHaveAttribute('aria-checked', 'true');
	await expect(gallery(page)).toHaveAttribute('aria-checked', 'false');
	await expect(page.getByRole('table')).toBeVisible();
	await expect(page.getByRole('cell', { name: 'acme' })).toBeVisible();
	await expect(page.getByRole('cell', { name: 'beta' })).toBeVisible();
	await expect(page.getByRole('link', { name: 'acme', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme',
	);

	// The bell counts writes, and this is none.
	await expect(page.getByRole('button', { name: /^Activity/ })).toHaveAccessibleName('Activity');

	await page.reload();
	await expect(gallery(page)).toHaveAttribute('aria-checked', 'true');
	expect(sent).toEqual([]);
	expect(await calls(page, token)).toEqual([]);
});

test('the toggle is absent when there is nothing to arrange', async ({ page }) => {
	await seed(page, {
		'GET /management/v1/me': {
			...ME_ADMIN,
			estate_admin: false,
			can_create_project: false,
			projects: [],
		},
		'GET /management/v1/projects': { projects: [] },
		'GET /management/v1/warehouses': { warehouses: [] },
	});
	await page.goto('/projects');
	await expect(page.getByText('You can reach no project yet')).toBeVisible();
	await expect(gallery(page)).toHaveCount(0);
	await expect(table(page)).toHaveCount(0);
});
