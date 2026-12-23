import { expect, test, type Locator, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { cellUnder } from '../table-cell';
import { warehouse } from '../warehouse';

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
const WAREHOUSE = warehouse('acme-wh', { bucket: 'acme-wh-bucket' });
const PROJECT = {
	project: 'acme',
	warehouses: [{ id: 'acme-wh', bucket: 'acme-wh-bucket', status: 'active' }],
	admins: [],
};

// The page shows times in the browser's zone.
test.use({ timezoneId: 'UTC' });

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
		'GET /management/v1/projects': { projects: [PROJECT] },
		'GET /management/v1/warehouses': {
			warehouses: [WAREHOUSE],
		},
		'GET /management/v1/warehouses/acme-wh': WAREHOUSE,
	});
	await seedLabels(page, [RAW_BRONZE, OWNED_GOLD]);
});

const RAW_BRONZE = { id: 'acme-wh$bronze', labels: { raw: null } };
const OWNED_GOLD = { id: 'acme-wh$gold', labels: { owner: 'research' } };

const seedLabels = (page: Page, labelled: readonly { id: string; labels: object }[]) =>
	page.request.post(`${MOCK_CATALOG}/__mock/labels`, {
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
			objects: labelled.map((object) => ({ kind: 'namespace', project: 'acme', ...object })),
		},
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
		await cellUnder(page, nsLink(page, 'acme-wh$bronze'), 'Namespace'),
	).not.toContainText('acme-wh ›');
	await expect(bronze).toContainText('1');
	await expect(bronze.locator('[data-slot="label-chips"]')).toHaveText('raw');
	await expect(bronze).toContainText('acme-wh');
	const gold = page.locator('tr', { has: nsLink(page, 'acme-wh$gold') });
	// Two of its own, and two in the namespace `deep` beneath it.
	await expect(await cellUnder(page, nsLink(page, 'acme-wh$gold'), 'Tables')).toHaveText('4');
	await expect(await cellUnder(page, nsLink(page, 'acme-wh$gold$deep'), 'Tables')).toHaveText('2');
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

test('a label finds nothing until the projects are read, and keeps what it found where a later read fails', async ({
	page,
}) => {
	const unread = {
		'GET /management/v1/projects': { status: 503, body: { detail: 'Service Unavailable' } },
		// The mock answers it from the listing.
		'GET /management/v1/projects/acme': PROJECT,
	};
	await page.clock.install();
	await seed(page, unread);
	await page.goto('/projects/acme/namespaces?label=owner');
	await expect(page.getByTestId('label-read-notice')).toContainText('No labels could be read');
	await seed(page, { 'GET /management/v1/projects': { projects: [PROJECT] } });
	await page.getByTestId('project-switcher').click();
	await page.getByRole('menuitem', { name: 'Try again' }).click();
	await expect(nsLink(page, 'acme-wh$gold')).toBeVisible();

	await seed(page, unread);
	await page.clock.fastForward('00:10');
	await page.getByRole('link', { name: 'Overview', exact: true }).click();
	await expect(page).toHaveURL(/\/projects\/acme$/);
	await page.goBack();
	await expect(page.getByTestId('out-of-date')).toBeVisible();
	await expect(await cellUnder(page, nsLink(page, 'acme-wh$gold'), 'Labels')).toHaveText(
		'owner=research',
	);
});

test('New namespace creates one in the chosen warehouse through the spec door, and lists it', async ({
	page,
}) => {
	// With the mode `Create` the catalog refuses a name that is already in use.
	await seed(page, {
		'POST /v1/namespace/acme-wh%24raw/create': { properties: {} },
		'POST /v1/namespace/acme-wh%24gold/create': {
			status: 409,
			body: { code: 2, detail: 'namespace already exists: acme-wh$gold' },
		},
	});
	await page.goto('/projects/acme/namespaces');
	await page.getByRole('button', { name: 'New namespace' }).click();
	const form = page.getByRole('form', { name: 'Create namespace' });
	await expect(form.locator('#create-hint')).toHaveText('Creating needs a warehouse and a name.');
	await form.getByLabel('Warehouse').click();
	await page.getByRole('option', { name: 'acme-wh', exact: true }).click();
	await form.getByRole('textbox', { name: 'Name' }).fill('a$b');
	await expect(form.getByRole('textbox', { name: 'Name' })).toHaveAttribute('aria-invalid', 'true');
	await expect(form.getByRole('alert')).toContainText('A name holds no $');
	await form.getByRole('textbox', { name: 'Name' }).fill('gold');
	await form.getByRole('button', { name: 'Create' }).click();
	await expect(form.getByRole('alert')).toHaveText('acme-wh already has a namespace of that name.');
	await form.getByRole('textbox', { name: 'Name' }).fill('raw');
	await seed(page, {
		'GET /v1/namespace/acme-wh/list': { namespaces: ['bronze', 'gold', 'raw', 'silver'] },
	});
	await form.getByRole('button', { name: 'Create' }).click();

	await expect
		.poll(async () => await callTo(page, '/v1/namespace/acme-wh%24raw/create'))
		.toMatchObject({ method: 'POST', body: { mode: 'Create' } });
	await expect(page.getByRole('dialog')).toHaveCount(0);
	await expect(page.getByRole('status').filter({ hasText: 'Created' })).toHaveText(
		'Created acme-wh › raw.',
	);
	await expect(nsLink(page, 'acme-wh$raw')).toBeVisible();
});

/** Opens the question about dropping a namespace of the warehouse. */
async function openDrop(page: Page, name: string): Promise<Locator> {
	await page.goto('/projects/acme/namespaces');
	await page.getByRole('button', { name: `Drop namespace ${name}`, exact: true }).click();
	const dialog = page.getByRole('alertdialog', { name: `Drop the namespace ${name}` });
	await expect(dialog).toBeVisible();
	return dialog;
}

const drop = (dialog: Locator) => dialog.getByRole('button', { name: 'Drop namespace' });

test('a dropped namespace leaves the list and the tree, and Undo brings it back to both', async ({
	page,
}) => {
	const uuid = '5e883388-5ab8-46ff-b835-7d29bf4a72f6';
	const undrop = `/management/v1/namespace/acme-wh%24bronze/undrop?uuid=${uuid}`;
	await seed(page, {
		'GET /management/v1/warehouses/acme-wh/statistics?namespace=acme-wh%24bronze': {
			tables: 13,
			namespaces: 4,
		},
		'GET /management/v1/namespace/acme-wh%24bronze/tasks': [
			{
				kind: 'namespace',
				id: 'acme-wh$bronze',
				uuid,
				location: 's3://acme-wh-bucket/bronze',
				dropped_by: 'user:alice',
				dropped_at: '2025-12-23T14:12:00Z',
				expires_at: '2035-12-30T14:12:00Z',
			},
		],
		[`POST ${undrop}`]: { properties: {} },
		// The question reads which namespace it is about, because an older one of the name can be in the trash.
		'POST /v1/namespace/acme-wh%24bronze/describe': { properties: { 'rask.uuid': uuid } },
	});
	await page.clock.install();
	const dialog = await openDrop(page, 'bronze');
	const inTree = page.getByRole('treeitem', { name: 'bronze', exact: true, includeHidden: true });
	await expect(inTree).toHaveCount(1);
	await expect(dialog).toContainText(
		'It holds 13 tables and 4 namespaces, dropped with it, every version, tag and branch included.',
	);
	await expect(dialog).toContainText('It can be restored for 7 days, until');
	// Set before the click, because the page reads the lists again as part of the drop.
	await seed(page, {
		'GET /management/v1/tables': AFTER_DROP,
		'GET /v1/namespace/acme-wh/list': AFTER_DROP_LISTED,
	});
	await seedLabels(page, [{ ...RAW_BRONZE, labels: {} }]);
	// What was read within the last second is not read again after the drop, and would still have the label.
	await page.clock.fastForward('00:10');
	await dialog.getByLabel('Type bronze to confirm').fill('bronze');
	await drop(dialog).click();

	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	await expect(nsLink(page, 'acme-wh$bronze')).toHaveCount(0);
	await expect(inTree).toHaveCount(0);
	await expect(nsLink(page, 'acme-wh$gold')).toBeVisible();
	expect(await callTo(page, '/v1/namespace/acme-wh%24bronze/drop')).toMatchObject({
		method: 'POST',
		body: { behavior: 'Cascade' },
	});
	await expect(page.getByText('Dropped acme-wh › bronze', { exact: true })).toBeVisible();
	await expect(
		page.getByText('It can be restored until 30 Dec 2035, 14:12.', { exact: true }),
	).toBeVisible();

	await seed(page, {
		'GET /management/v1/tables': ALL_TABLES,
		'GET /v1/namespace/acme-wh/list': LISTED,
	});
	await seedLabels(page, [RAW_BRONZE]);
	await page.getByRole('button', { name: 'Undo', exact: true }).click();
	await expect(page.getByText('Restored acme-wh › bronze', { exact: true })).toBeVisible();
	await expect(await cellUnder(page, nsLink(page, 'acme-wh$bronze'), 'Labels')).toHaveText('raw');
	await expect(inTree).toHaveCount(1);
	expect(await callTo(page, undrop)).toMatchObject({ method: 'POST' });
	await page.getByRole('button', { name: 'Open', exact: true }).click();
	await expect(page).toHaveURL(/\/projects\/acme\/namespaces\/acme-wh%24bronze$/);
});

test('a drop waits for the namespace’s name, and cancelling it drops nothing', async ({ page }) => {
	const dialog = await openDrop(page, 'gold');
	const name = dialog.getByLabel('Type gold to confirm');
	await expect(drop(dialog)).toBeDisabled();
	await name.fill('Gold');
	await expect(drop(dialog)).toBeDisabled();
	await name.fill('gold');
	await expect(drop(dialog)).toBeEnabled();
	await dialog.getByRole('button', { name: 'Cancel' }).click();
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	expect(await callTo(page, '/v1/namespace/acme-wh%24gold/drop')).toBeUndefined();
	await expect(nsLink(page, 'acme-wh$gold')).toBeVisible();
});

for (const { over, body, problem, hold, link } of [
	{
		over: 'dropped tables that can still be restored into it',
		body: {
			type: 'https://lance.org/problems/heldintrasherror',
			title: 'HeldInTrashError',
			status: 409,
			code: 3,
			holds: ['acme-wh$silver$features', 'acme-wh$silver$scans'],
			detail: "namespace 'acme-wh$silver' is where 2 dropped object(s) would be restored",
		},
		problem: 'Not dropped: what was dropped from it before can still be restored into it.',
		hold: 'Restore these first, from the trash on the warehouse’s page: acme-wh › silver › features, acme-wh › silver › scans.',
		link: '/projects/acme/warehouses/acme-wh',
	},
	{
		over: 'a protected table in it',
		body: {
			type: 'https://lance.org/problems/protectedtableerror',
			title: 'ProtectedTableError',
			status: 409,
			code: 3,
			protected: 'acme-wh$silver$features',
			detail: "table 'acme-wh$silver$features' is protected against deletion",
		},
		problem: 'Not dropped: a table in it is protected.',
		hold: 'First clear the protection of acme-wh › silver › features, under Settings on its page.',
		link: '/projects/acme/tables/acme-wh%24silver%24features',
	},
]) {
	test(`a drop refused over ${over} says in its dialog what to do first, with the way there`, async ({
		page,
	}) => {
		await seed(page, { 'POST /v1/namespace/acme-wh%24silver/drop': { status: 409, body } });
		const dialog = await openDrop(page, 'silver');
		await dialog.getByLabel('Type silver to confirm').fill('silver');
		await drop(dialog).click();

		await expect(dialog.getByRole('alert')).toHaveText(problem);
		await expect(dialog.getByTestId('drop-hold')).toHaveText(hold);
		await expect(dialog.getByTestId('drop-hold').getByRole('link')).toHaveAttribute('href', link);
	});
}

test('a drop that may not be made, or that nothing confirms, says so in its dialog, which stays open', async ({
	page,
}) => {
	const door = 'POST /v1/namespace/acme-wh%24gold/drop';
	await seed(page, { [door]: { status: 403, body: { detail: 'forbidden' } } });
	const dialog = await openDrop(page, 'gold');
	await dialog.getByLabel('Type gold to confirm').fill('gold');
	await drop(dialog).click();
	await expect(dialog.getByRole('alert')).toHaveText(
		'You may not drop this namespace: only a modifier or an owner of it may.',
	);
	await seed(page, { [door]: { status: 500, body: { detail: 'Internal Server Error' } } });
	await drop(dialog).click();
	await expect(dialog.getByRole('alert')).toHaveText(
		'Not confirmed: the catalog failed (HTTP 500), so it may have been dropped. Reload to see.',
	);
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
	await expect(gold.getByRole('button', { name: 'Drop namespace gold' })).toBeVisible();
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
