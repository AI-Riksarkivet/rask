import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { postsTo, seed as seedFor } from '../mock-client';

// Creating a project sends three writes: the project, its first warehouse and the grant for its admin. Any of them can fail
// after the ones before it succeeded.

const created = (id: string, project: string, bucket: string) => ({
	status: 200,
	body: {
		id,
		project,
		bucket,
		root_uri: `s3://${bucket}`,
		status: 'active',
		created_at: '2026-07-01T00:00:00Z',
	},
});

let token: string;

const seed = (page: Page, routes: Record<string, unknown>): Promise<void> =>
	seedFor(page, token, routes);

const warehousePosts = (page: Page): Promise<unknown[]> =>
	postsTo(page, token, '/management/v1/warehouses');

const writtenTuples = (page: Page): Promise<unknown[]> =>
	postsTo(page, token, '/management/v1/access/tuples');

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await seed(page, {
		'GET /management/v1/me': ME_ADMIN,
		'GET /management/v1/projects': { projects: [] },
		'POST /management/v1/projects': { project: 'acme', warehouses: [], admins: [] },
		'POST /management/v1/access/tuples': {
			user: 'user:alice',
			relation: 'admin',
			object: 'project:acme',
		},
	});
});

test('creates the project and its warehouse and grants the initial admin, with the exact wire bodies', async ({
	page,
}) => {
	await seed(page, { 'POST /management/v1/warehouses': created('acme-wh', 'acme', 'acme-wh') });
	await page.goto('/projects');
	await page.getByRole('button', { name: 'New project' }).click();
	const dialog = page.getByRole('dialog');
	await dialog.getByLabel('Project name').fill('acme');
	await dialog.getByLabel('Warehouse id', { exact: true }).fill('acme-wh');
	// The signed-in person, from `/management/v1/me`.
	await expect(dialog.getByLabel('Initial admin')).toHaveValue('alice');
	// Read after the create.
	await seed(page, {
		'GET /management/v1/projects': {
			projects: [
				{
					project: 'acme',
					warehouses: [{ id: 'acme-wh', bucket: 'acme-wh', status: 'active' }],
					admins: [],
				},
			],
		},
	});
	await dialog.getByRole('button', { name: 'Create project' }).click();
	// Checked first, because the message disappears after about 4 s. It also means that all writes are done.
	await expect(
		page.getByText('Project acme created — warehouse acme-wh, admin alice.'),
	).toBeVisible();
	await expect
		.poll(async () => warehousePosts(page))
		.toEqual([{ id: 'acme-wh', project: 'acme', bucket: null, protected: false }]);
	await expect
		.poll(async () => writtenTuples(page))
		.toEqual([{ user: 'alice', relation: 'admin', object: 'project:acme' }]);
	await expect(page.locator('a[href="/projects/acme"]')).toContainText('1 warehouse');
});

test('gold warehouse and admin grant are optional — one create, no tuple', async ({ page }) => {
	await seed(page, { 'POST /management/v1/warehouses': created('solo-wh', 'solo', 'solo-bucket') });
	await page.goto('/projects');
	await page.getByRole('button', { name: 'New project' }).click();
	const dialog = page.getByRole('dialog');
	const create = dialog.getByRole('button', { name: 'Create project' });
	await expect(create).toBeDisabled();
	await expect(create).toHaveAccessibleDescription(
		'Creating a project needs a project name and a first warehouse id.',
	);
	await dialog.getByLabel('Project name').fill('solo');
	await expect(create).toHaveAccessibleDescription(
		'Creating a project needs a first warehouse id.',
	);
	await dialog.getByLabel('Warehouse id', { exact: true }).fill('solo-wh');
	await dialog.getByLabel('Warehouse bucket').fill('solo-bucket');
	await dialog.getByLabel('Initial admin').clear();
	await dialog.getByRole('button', { name: 'Create project' }).click();
	// Wait for the message first: only then is it certain that no grant follows.
	await expect(page.getByText('Project solo created — warehouse solo-wh.')).toBeVisible();
	expect(await warehousePosts(page)).toEqual([
		{ id: 'solo-wh', project: 'solo', bucket: 'solo-bucket', protected: false },
	]);
	expect(await writtenTuples(page)).toEqual([]);
});

test('a denied first create toasts the failure and keeps the dialog open for a retry', async ({
	page,
}) => {
	await seed(page, {
		'POST /management/v1/warehouses': { status: 403, body: { detail: 'forbidden' } },
	});
	await page.goto('/projects');
	await page.getByRole('button', { name: 'New project' }).click();
	const dialog = page.getByRole('dialog');
	await dialog.getByLabel('Project name').fill('acme');
	await dialog.getByLabel('Warehouse id', { exact: true }).fill('acme-wh');
	await dialog.getByRole('button', { name: 'Create project' }).click();
	await expect(dialog.getByRole('alert')).toHaveText(
		'Denied: provisioning warehouse acme-wh needs project-admin or estate-admin access.',
	);
	expect(await writtenTuples(page)).toEqual([]);
	await expect(page.getByRole('dialog')).toBeVisible();
});

test('a failed admin grant is a NAMED partial outcome, not a fake success', async ({ page }) => {
	await seed(page, {
		'POST /management/v1/warehouses': created('acme-wh', 'acme', 'acme-wh'),
		'POST /management/v1/access/tuples': { status: 403, body: { detail: 'forbidden' } },
	});
	await page.goto('/projects');
	await page.getByRole('button', { name: 'New project' }).click();
	const dialog = page.getByRole('dialog');
	await dialog.getByLabel('Project name').fill('acme');
	await dialog.getByLabel('Warehouse id', { exact: true }).fill('acme-wh');
	await dialog.getByRole('button', { name: 'Create project' }).click();
	await expect(
		page.getByText(/Project acme created with acme-wh, but admin grant for alice failed/),
	).toBeVisible();
	await expect(page.getByText(/^Project acme created — /)).toHaveCount(0);
});
