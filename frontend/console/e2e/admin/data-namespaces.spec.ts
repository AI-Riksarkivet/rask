import { expect, test, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { cellUnder } from '../table-cell';

// A project's Namespaces page. The namespaces come from each warehouse's own listing, the table counts from the list of
// tables. Every id starts with its warehouse: `acme-wh$bronze$events`.

type Body = Record<string, unknown>;

const ALL_TABLES = {
	tables: ['acme-wh$bronze$events', 'acme-wh$gold$catalog', 'acme-wh$gold$metrics'],
};
/** The tables left when `acme-wh$bronze` is dropped. */
const AFTER_DROP = { tables: ['acme-wh$gold$catalog', 'acme-wh$gold$metrics'] };
/** `silver` has no tables. */
const LISTED = { namespaces: ['bronze', 'gold', 'silver'] };
const AFTER_DROP_LISTED = { namespaces: ['gold', 'silver'] };

let token: string;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

const calls = async (page: Page): Promise<Body[]> => {
	const res = await page.request.get(`${MOCK_CATALOG}/__mock/calls`, {
		headers: { authorization: `Bearer ${token}` },
	});
	return ((await res.json()) as { calls: Body[] }).calls;
};

const callTo = async (page: Page, path: string): Promise<Body | undefined> =>
	(await calls(page)).find((c) => c.path === path);

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await seed(page, {
		'GET /management/v1/tables': ALL_TABLES,
		'GET /v1/namespace/%24/list': { namespaces: ['acme-wh'] },
		'GET /v1/namespace/acme-wh/list': LISTED,
		'POST /v1/namespace/acme-wh%24bronze/drop': {},
		'POST /v1/namespace/acme-wh%24gold/drop': {},
		'GET /management/v1/projects': {
			projects: [
				{
					project: 'acme',
					warehouses: [{ id: 'acme-wh', bucket: 'acme-wh-bucket', status: 'active' }],
					admins: [],
				},
			],
		},
		'GET /management/v1/warehouses': {
			warehouses: [
				{
					id: 'acme-wh',
					project: 'acme',
					bucket: 'acme-wh-bucket',
					root_uri: 's3://acme-wh-bucket',
					created_at: '2026-07-01T00:00:00Z',
					status: 'active',
				},
			],
		},
	});
	await page.request.post(`${MOCK_CATALOG}/__mock/labels`, {
		data: {
			bearer: token,
			definitions: [
				{ project: 'acme', name: 'raw', scope: ['namespace'], kind: 'marker' },
				{
					project: 'acme',
					name: 'owner',
					scope: ['namespace'],
					kind: 'enumerated',
					allowed_values: ['data-eng', 'research'],
				},
			],
			objects: [
				{ kind: 'namespace', id: 'acme-wh$bronze', project: 'acme', labels: { raw: null } },
				{ kind: 'namespace', id: 'acme-wh$gold', project: 'acme', labels: { owner: 'research' } },
			],
		},
	});
});

/** The link of a namespace's row, by the namespace's full id. */
const nsLink = (page: Page, id: string) =>
	page.getByRole('cell').getByRole('link', {
		name: id.split('$').slice(1).join(' › '),
		exact: true,
	});

test('lists one sortable row per namespace with table counts and the labels each carries', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/tables': {
			tables: [...ALL_TABLES.tables, 'acme-wh$gold$deep$one', 'acme-wh$gold$deep$two'],
		},
	});
	await page.goto('/projects/acme/namespaces');
	await expect(page.getByRole('heading', { name: 'Namespaces' })).toBeVisible();
	const bronze = page.locator('tr', { has: nsLink(page, 'acme-wh$bronze') });
	// The warehouse has a column of its own.
	await expect(
		await cellUnder(page, nsLink(page, 'acme-wh$bronze'), 'namespace'),
	).not.toContainText('acme-wh ›');
	await expect(bronze).toContainText('1');
	await expect(bronze.locator('[data-slot="label-chips"]')).toHaveText('raw');
	await expect(bronze).toContainText('acme-wh');
	const gold = page.locator('tr', { has: nsLink(page, 'acme-wh$gold') });
	// Two of its own, and two in the namespace `deep` beneath it.
	await expect(await cellUnder(page, nsLink(page, 'acme-wh$gold'), 'tables')).toHaveText('4');
	await expect(await cellUnder(page, nsLink(page, 'acme-wh$gold$deep'), 'tables')).toHaveText('2');
	await expect(gold.locator('[data-slot="label-chips"]')).toHaveText('owner=research');
	const silver = page.locator('tr', { has: nsLink(page, 'acme-wh$silver') });
	await expect(silver).toContainText('0');
	await expect(nsLink(page, 'acme-wh$bronze')).toHaveAttribute(
		'href',
		'/projects/acme/namespaces/acme-wh%24bronze',
	);
	await page.getByPlaceholder('Search namespaces…').fill('bronze');
	await expect(nsLink(page, 'acme-wh$gold')).toHaveCount(0);
	await expect(nsLink(page, 'acme-wh$bronze')).toBeVisible();
});

test('the label filter narrows the namespaces to those carrying it, in the URL', async ({
	page,
}) => {
	await page.goto('/projects/acme/namespaces');
	await expect(nsLink(page, 'acme-wh$bronze')).toBeVisible();
	await page.getByLabel('Label filter').click();
	await page.getByRole('option', { name: 'owner' }).click();
	await expect(page).toHaveURL(/[?&]label=owner(&|$)/);
	await expect(nsLink(page, 'acme-wh$gold')).toBeVisible();
	await expect(nsLink(page, 'acme-wh$bronze')).toHaveCount(0);
	await expect(nsLink(page, 'acme-wh$silver')).toHaveCount(0);
});

test('New namespace creates one in the chosen warehouse through the spec door, and lists it', async ({
	page,
}) => {
	// With the mode `Create` the catalog refuses a name that is already in use.
	await seed(page, { 'POST /v1/namespace/acme-wh%24raw/create': { properties: {} } });
	await page.goto('/projects/acme/namespaces');
	await page.getByRole('button', { name: 'New namespace' }).click();
	const form = page.getByRole('form', { name: 'Create namespace' });
	await expect(form.locator('#create-hint')).toHaveText('Creating needs a warehouse and a name.');
	await form.getByLabel('Warehouse').click();
	await page.getByRole('option', { name: 'acme-wh', exact: true }).click();
	await form.getByRole('textbox', { name: 'Name' }).fill('a$b');
	await expect(form.getByRole('textbox', { name: 'Name' })).toHaveAttribute('aria-invalid', 'true');
	await expect(form.getByRole('alert')).toContainText('A name holds no $');
	await form.getByRole('textbox', { name: 'Name' }).fill('raw');
	await seed(page, {
		'GET /v1/namespace/acme-wh/list': { namespaces: ['bronze', 'gold', 'raw', 'silver'] },
	});
	await form.getByRole('button', { name: 'Create' }).click();

	await expect
		.poll(async () => await callTo(page, '/v1/namespace/acme-wh%24raw/create'))
		.toMatchObject({ method: 'POST', body: { mode: 'Create' } });
	await expect(page.getByRole('dialog')).toHaveCount(0);
	await expect(page.getByRole('status').filter({ hasText: 'created' })).toContainText(
		'namespace acme-wh$raw created',
	);
	await expect(nsLink(page, 'acme-wh$raw')).toBeVisible();
});

test('a person drops a namespace with everything in it, and it leaves the list', async ({
	page,
}) => {
	await page.goto('/projects/acme/namespaces');
	await expect(nsLink(page, 'acme-wh$bronze')).toBeVisible();
	// Set before the click, because the page reads the list again as part of the drop.
	await seed(page, {
		'GET /management/v1/tables': AFTER_DROP,
		'GET /v1/namespace/acme-wh/list': AFTER_DROP_LISTED,
		'GET /management/v1/warehouses/acme-wh/statistics?namespace=acme-wh%24bronze': {
			tables: 13,
			namespaces: 4,
		},
	});
	await page.getByRole('button', { name: 'Drop namespace acme-wh$bronze', exact: true }).click();
	const dialog = page.getByRole('alertdialog');
	await expect(dialog).toContainText('Drop namespace acme-wh$bronze');
	await expect(dialog).toContainText('also drop the 13 tables and 4 namespaces inside');
	await dialog.getByRole('checkbox').check(); // Cascade, because `bronze` has a table.
	await dialog.getByRole('button', { name: 'Drop', exact: true }).click();
	await expect
		.poll(async () => await callTo(page, '/v1/namespace/acme-wh%24bronze/drop'))
		.toMatchObject({ method: 'POST', body: { behavior: 'Cascade' } });
	// A dialog that stayed open could send the drop again.
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	await expect(nsLink(page, 'acme-wh$bronze')).toHaveCount(0);
	await expect(nsLink(page, 'acme-wh$gold')).toBeVisible();
	await expect(page.getByRole('status').filter({ hasText: 'dropped' })).toContainText(
		'namespace acme-wh$bronze dropped (cascade)',
	);
});

test('a drop takes nothing along unless the person asked for it', async ({ page }) => {
	await page.goto('/projects/acme/namespaces');
	await page.getByRole('button', { name: 'Drop namespace acme-wh$gold', exact: true }).click();
	const dialog = page.getByRole('alertdialog');
	await expect(dialog).toContainText('Drop namespace acme-wh$gold');
	// The cascade box stays empty, so the drop must be sent as `Restrict`, which refuses a namespace that is not empty.
	await dialog.getByRole('button', { name: 'Drop', exact: true }).click();
	await expect
		.poll(async () => await callTo(page, '/v1/namespace/acme-wh%24gold/drop'))
		.toMatchObject({ method: 'POST', body: { behavior: 'Restrict' } });
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
});

test('a drop that would end the recovery of dropped tables is refused in its dialog, which names them', async ({
	page,
}) => {
	const detail =
		"namespace 'acme-wh$silver' is where 2 dropped object(s) in the trash would be restored: undrop them first, " +
		'or drop the namespace with behavior=Cascade under a grace period, which keeps it restorable too';
	await seed(page, {
		'POST /v1/namespace/acme-wh%24silver/drop': {
			status: 409,
			body: {
				type: 'https://lance.org/problems/heldintrasherror',
				title: 'HeldInTrashError',
				status: 409,
				code: 3,
				holds: ['acme-wh$silver$features', 'acme-wh$silver$features'],
				detail,
				error: detail,
			},
		},
	});
	await page.goto('/projects/acme/namespaces');
	await page.getByRole('button', { name: 'Drop namespace acme-wh$silver', exact: true }).click();
	const dialog = page.getByRole('alertdialog');
	// Someone who may skip the recovery window gets no refusal, so the loss is said before the drop.
	await expect(dialog).toContainText(
		'Whatever was dropped from it earlier can then no longer be restored.',
	);
	await dialog.getByRole('button', { name: 'Drop', exact: true }).click();

	const held = dialog.getByTestId('drop-hold');
	await expect(held).toContainText(
		'Not dropped: 2 dropped objects can still be restored into this namespace.',
	);
	// Two tables of one name were dropped, and both would be lost.
	await expect(held.getByRole('listitem')).toHaveText([
		'acme-wh › silver › features',
		'acme-wh › silver › features',
	]);
	await expect(held.getByRole('link', { name: 'the warehouse’s page' })).toHaveAttribute(
		'href',
		'/projects/acme/warehouses/acme-wh',
	);
	await expect(nsLink(page, 'acme-wh$silver')).toBeVisible();
});

test('cancelling a drop drops nothing', async ({ page }) => {
	await page.goto('/projects/acme/namespaces');
	await page.getByRole('button', { name: 'Drop namespace acme-wh$gold', exact: true }).click();
	await page.getByRole('alertdialog').getByRole('button', { name: 'Cancel' }).click();
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	expect(await callTo(page, '/v1/namespace/acme-wh%24gold/drop')).toBeUndefined();
	await expect(nsLink(page, 'acme-wh$gold')).toBeVisible();
});

test('a row offers its drop, and the header New namespace, only where the reader may, the page judged in one batch', async ({
	page,
}) => {
	await page.request.post(`${MOCK_CATALOG}/__mock/permissions`, {
		data: {
			bearer: token,
			deny: ['namespace acme-wh$bronze can_delete', 'warehouse acme-wh can_create_namespace'],
		},
	});
	await page.goto('/projects/acme/namespaces');
	const bronze = page.locator('tr', { has: nsLink(page, 'acme-wh$bronze') });
	const gold = page.locator('tr', { has: nsLink(page, 'acme-wh$gold') });
	await expect(gold.getByRole('button', { name: 'Drop namespace acme-wh$gold' })).toBeVisible();
	await expect(bronze).toBeVisible();
	await expect(bronze.getByRole('button', { name: /^Drop namespace/ })).toHaveCount(0);
	await expect(page.getByRole('button', { name: 'New namespace' })).toHaveCount(0);
	const judged = (await calls(page)).filter(
		(c) => c.path === '/management/v1/access/my-permissions',
	);
	expect(judged).toHaveLength(1);
	expect(judged[0]?.body).toEqual({
		items: [
			{ kind: 'warehouse', id: 'acme-wh', relations: ['can_create_namespace'] },
			...['acme-wh$bronze', 'acme-wh$gold', 'acme-wh$silver'].map((id) => ({
				kind: 'namespace',
				id,
				relations: ['can_delete'],
			})),
		],
	});
});

test('a refused drop says so and keeps the namespace listed', async ({ page }) => {
	await seed(page, {
		'POST /v1/namespace/acme-wh%24gold/drop': { status: 403, body: { detail: 'forbidden' } },
	});
	await page.goto('/projects/acme/namespaces');
	await page.getByRole('button', { name: 'Drop namespace acme-wh$gold', exact: true }).click();
	await page.getByRole('alertdialog').getByRole('button', { name: 'Drop', exact: true }).click();
	await expect(page.getByRole('alert').filter({ hasText: 'Denied' })).toContainText(
		'Denied: dropping acme-wh$gold needs the modify access level (can_delete).',
	);
	await expect(nsLink(page, 'acme-wh$gold')).toBeVisible();
});

test('a warehouse whose listing failed says so — it never reads as "no namespaces"', async ({
	page,
}) => {
	// Only a warehouse's listing shows its empty namespaces, so the page must say which listing failed. The catalog answers
	// 403 for a deactivated warehouse.
	await seed(page, {
		'GET /v1/namespace/acme-wh/list': { status: 403, body: { detail: 'warehouse deactivated' } },
	});
	await page.goto('/projects/acme/namespaces');
	await expect(page.getByTestId('namespaces-partial')).toContainText(
		'The namespaces of warehouse acme-wh could not be listed',
	);
	await expect(page.getByTestId('namespaces-partial')).toContainText('warehouse deactivated');
	// Namespaces that have tables are still listed.
	await expect(nsLink(page, 'acme-wh$bronze')).toBeVisible();
	await expect(nsLink(page, 'acme-wh$silver')).toHaveCount(0);
});
