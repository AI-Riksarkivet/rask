import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { postsTo, seed as seedFor } from '../mock-client';
import { pasteSubject } from '../principal-field';
import { warehouse } from '../warehouse';

// Creating a project sends three writes: the project, its first warehouse and the grant for its admin. Any of them can fail
// after the ones before it succeeded.

const created = (id: string, project: string, bucket: string) => ({
	status: 200,
	body: warehouse(id, { project, bucket }),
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
	await dialog.getByLabel('Name of its first warehouse').fill('acme-wh');
	await pasteSubject(page, dialog, 'Its admin', 'dex~bob');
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
	await expect(page.getByText('Created the project acme', { exact: true })).toBeVisible();
	await expect(page.getByText('Its first warehouse is acme-wh.', { exact: true })).toBeVisible();
	await expect
		.poll(async () => warehousePosts(page))
		.toEqual([{ id: 'acme-wh', project: 'acme', bucket: null }]);
	await expect
		.poll(async () => writtenTuples(page))
		.toEqual([{ user: 'dex~bob', relation: 'admin', object: 'project:acme' }]);
	await expect(page.locator('a[href="/projects/acme"]')).toContainText('1 warehouse');
});

test('without another admin no grant is sent, and the form says what it still needs', async ({
	page,
}) => {
	await seed(page, { 'POST /management/v1/warehouses': created('solo-wh', 'solo', 'solo-bucket') });
	await page.goto('/projects');
	await page.getByRole('button', { name: 'New project' }).click();
	const dialog = page.getByRole('dialog');
	const create = dialog.getByRole('button', { name: 'Create project' });
	await expect(create).toBeDisabled();
	await expect(create).toHaveAccessibleDescription(
		'Creating a project needs a name and a name for its first warehouse.',
	);
	await dialog.getByLabel('Project name').fill('solo');
	await expect(create).toHaveAccessibleDescription(
		'Creating a project needs a name for its first warehouse.',
	);
	await dialog.getByLabel('Name of its first warehouse').fill('solo-wh');
	await dialog.getByLabel('Bucket').fill('solo-bucket');
	await expect(dialog).toContainText('You are its admin in any case.');
	await dialog.getByRole('button', { name: 'Create project' }).click();
	// Wait for the message first: only then is it certain that no grant follows.
	await expect(page.getByText('Created the project solo', { exact: true })).toBeVisible();
	expect(await warehousePosts(page)).toEqual([
		{ id: 'solo-wh', project: 'solo', bucket: 'solo-bucket' },
	]);
	expect(await writtenTuples(page)).toEqual([]);
});

test('a project whose warehouse was refused stays made, and the next try creates its warehouse alone', async ({
	page,
}) => {
	await seed(page, {
		'POST /management/v1/warehouses': {
			status: 409,
			body: { code: 2, detail: "warehouse 'acme-wh' is already registered to another project" },
		},
	});
	await page.goto('/projects');
	await page.getByRole('button', { name: 'New project' }).click();
	const dialog = page.getByRole('dialog');
	await dialog.getByLabel('Project name').fill('acme');
	await dialog.getByLabel('Name of its first warehouse').fill('acme-wh');
	await dialog.getByRole('button', { name: 'Create project' }).click();
	await expect(dialog.getByRole('alert')).toHaveText(
		"The project acme is made, but not its warehouse acme-wh. The catalog refused it: warehouse 'acme-wh' is already registered to another project.",
	);
	expect(await writtenTuples(page)).toEqual([]);
	await expect(dialog.getByLabel('Project name')).toBeDisabled();

	await seed(page, { 'POST /management/v1/warehouses': created('acme-2', 'acme', 'acme-2') });
	await dialog.getByLabel('Name of its first warehouse').fill('acme-2');
	await dialog.getByRole('button', { name: 'Create its warehouse' }).click();
	await expect(page.getByText('Created the project acme', { exact: true })).toBeVisible();
	expect(await postsTo(page, token, '/management/v1/projects')).toHaveLength(1);
	expect(await warehousePosts(page)).toMatchObject([{ id: 'acme-wh' }, { id: 'acme-2' }]);
});

test('a create that is not confirmed keeps its question open and says so, and the next try grants the admin named in it', async ({
	page,
}) => {
	await seed(page, { 'POST /management/v1/warehouses': created('acme-wh', 'acme', 'acme-wh') });
	let answer = (): void => {};
	const held = new Promise<void>((resolve) => (answer = resolve));
	await page.route('**/api/catalog/management/v1/projects', async (route) => {
		if (route.request().method() !== 'POST') return route.fallback();
		await held;
		await route.fulfill({ status: 503, json: { detail: 'Service Unavailable' } });
	});
	await page.goto('/projects');
	await page.getByRole('button', { name: 'New project' }).click();
	const dialog = page.getByRole('dialog');
	await dialog.getByLabel('Project name').fill('acme');
	await dialog.getByLabel('Name of its first warehouse').fill('acme-wh');
	await pasteSubject(page, dialog, 'Its admin', 'dex~bob');
	await dialog.getByRole('button', { name: 'Create project' }).click();
	await page.keyboard.press('Escape');
	await expect(page.locator('a[href="/projects/acme"]')).toHaveCount(0);
	await seed(page, {
		'GET /management/v1/projects': { projects: [{ project: 'acme', warehouses: [], admins: [] }] },
	});
	answer();
	await expect(dialog.getByRole('alert')).toHaveText(
		'Not confirmed: the catalog failed (HTTP 503), so the project acme may have been made. Trying again is safe: it is done once.',
	);
	await expect(page.locator('a[href="/projects/acme"]')).toHaveCount(1);

	await page.unroute('**/api/catalog/management/v1/projects');
	await dialog.getByRole('button', { name: 'Create project' }).click();
	await expect(page.getByText('Created the project acme', { exact: true })).toBeVisible();
	expect(await writtenTuples(page)).toEqual([
		{ user: 'dex~bob', relation: 'admin', object: 'project:acme' },
	]);
});

test('a failed admin grant is said beside the project that was made, not reported as a success', async ({
	page,
}) => {
	await seed(page, {
		'POST /management/v1/warehouses': created('acme-wh', 'acme', 'acme-wh'),
		'POST /management/v1/access/tuples': { status: 403, body: { detail: 'forbidden' } },
	});
	await page.goto('/projects');
	await page.getByRole('button', { name: 'New project' }).click();
	const dialog = page.getByRole('dialog');
	await dialog.getByLabel('Project name').fill('acme');
	await dialog.getByLabel('Name of its first warehouse').fill('acme-wh');
	await pasteSubject(page, dialog, 'Its admin', 'dex~bob');
	await dialog.getByRole('button', { name: 'Create project' }).click();
	await expect(
		page.getByText('Created the project acme, without its other admin', { exact: true }),
	).toBeVisible();
	await expect(
		page.getByText(
			'You may not make somebody else its admin: only an admin of the project may. You can add an admin on its Members page.',
			{ exact: true },
		),
	).toBeVisible();
});
