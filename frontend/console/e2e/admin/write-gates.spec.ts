import { expect, test, type Locator, type Page } from '@playwright/test';
import { MOCK_CATALOG } from './ports';
import { mockMe, signIn, TOKEN } from './session';
import { tableStats } from '../table-stats';

// A page offers a write only to a reader whom the catalog lets make it. The Members and Roles pages, the rows of the
// Namespaces list and what git declares have tests of their own.

const ORDERS = 'acme%24raw%24orders';
const FRESH = 'acme%24raw%24fresh';
const OLD = 'acme%24raw%24old';

const TABLE_ROUTES: Record<string, unknown> = {
	[`POST /v1/table/${ORDERS}/describe`]: {
		version: 3,
		location: 's3://acme/orders',
		schema: {
			fields: [
				{
					name: 'id',
					type: { type: 'int64' },
					nullable: false,
					metadata: { unit: 'count', 'rask.classification': 'pii' },
				},
			],
		},
	},
	[`POST /v1/table/${ORDERS}/stats`]: tableStats(100, 2048, 1),
	[`POST /v1/table/${ORDERS}/tags/list`]: { tags: { blessed: { version: 2, manifestSize: 512 } } },
	[`POST /v1/table/${ORDERS}/branches/list`]: {
		branches: { dev: { createAt: 1_700_000_100, manifestSize: 1024, parentVersion: 1 } },
	},
	[`POST /management/v1/table/${ORDERS}/branches/deleted/list`]: {
		branches: [
			{
				name: 'work',
				parent_branch: null,
				parent_version: 1,
				deleted_at: '2026-12-20T09:15:00Z',
				expires_at: '2027-01-20T09:15:00Z',
			},
		],
	},
	[`POST /v1/table/${ORDERS}/index/list`]: { indexes: [] },
	[`POST /management/v1/table/${ORDERS}/policy/describe`]: {
		kind: 'table',
		id: 'acme$raw$orders',
		set: false,
	},
	[`GET /management/v1/table/${ORDERS}/history`]: {
		table: 'acme$raw$orders',
		versions: [
			{ version: 3, timestamp: '2026-12-20T10:00:00Z', operation: 'Append' },
			{ version: 2, timestamp: '2026-12-19T10:00:00Z', operation: 'Append' },
		],
	},
};

const FIRST_OLD = '7c1d2e3f-0000-4000-8000-000000000001';
const LATER_OLD = '7c1d2e3f-0000-4000-8000-000000000002';
const STAGING = '7c1d2e3f-0000-4000-8000-000000000003';
const dropped = (kind: 'table' | 'namespace', id: string, uuid: string, day: number) => ({
	kind,
	id,
	uuid,
	location: 's3://acme/dropped',
	dropped_by: 'dex~alice',
	dropped_at: `2026-12-${day}T09:15:00Z`,
	expires_at: `2027-01-${day}T09:15:00Z`,
	expired: false,
});
const undrop = (path: string, day: number): Control => [
	'button',
	`Undrop ${path}, dropped 2026-12-${day} 09:15:00 UTC`,
];

const WAREHOUSE = {
	id: 'acme',
	project: 'acme',
	bucket: 'acme',
	root_uri: 's3://acme',
	created_at: '2026-07-01T00:00:00Z',
	status: 'active',
};

/** The label `pii`, defined in the project `acme` and carried by the table and the namespace. */
const LABELS = {
	warehouses: { acme: 'acme' },
	definitions: [{ project: 'acme', name: 'pii', scope: ['table', 'namespace'], kind: 'marker' }],
	objects: [
		{ kind: 'table', id: 'acme$raw$orders', project: 'acme', labels: { pii: null } },
		{ kind: 'namespace', id: 'acme$raw', project: 'acme', labels: { pii: null } },
	],
};

type Control = readonly [role: 'button' | 'menuitem' | 'switch', name: string];
const buttons = (...names: string[]): Control[] => names.map((name) => ['button', name]);
const items = (...names: string[]): Control[] => names.map((name) => ['menuitem', name]);

const openSettings = (page: Page) => page.getByRole('button', { name: 'Settings' }).click();
const openDanger = async (page: Page) => {
	await openSettings(page);
	await page.getByRole('menuitem', { name: 'Rename, protect or drop…' }).click();
};

const ROW_WRITES = items('Columns…', 'Add rows…', 'Update or delete rows…', 'Indexes…');

const PLACES: {
	place: string;
	path: string;
	routes?: Record<string, unknown>;
	/** Opens what holds the controls. */
	open?: (page: Page) => Promise<void>;
	/** Each right that the catalog may refuse the reader, and the controls that are then not offered. The place's other
	 *  controls stay. */
	refusals: { deny: string[]; gone: Control[] }[];
}[] = [
	{
		place: 'a project’s Overview',
		path: '/projects/acme',
		refusals: [{ deny: ['can_administer'], gone: buttons('Delete project') }],
	},
	{
		place: 'the Warehouses list',
		path: '/projects/acme/warehouses',
		refusals: [
			{ deny: ['can_create_warehouse'], gone: buttons('Deactivate', 'Provision') },
			{ deny: ['can_administer'], gone: buttons('Delete warehouse acme') },
		],
	},
	{
		place: 'a warehouse’s trash',
		path: '/projects/acme/warehouses/acme',
		routes: {
			'GET /management/v1/warehouses/acme': { status: 200, body: WAREHOUSE },
			'GET /management/v1/warehouses/acme/trash': {
				objects: [
					dropped('table', 'acme$raw$old', FIRST_OLD, 20),
					dropped('table', 'acme$raw$old', LATER_OLD, 21),
					dropped('namespace', 'acme$staging', STAGING, 22),
				],
			},
		},
		// Two tables of one name were dropped, so only the uuid tells which one is refused.
		refusals: [
			{ deny: [`table ${FIRST_OLD} can_drop`], gone: [undrop('acme › raw › old', 20)] },
			{ deny: [`table ${LATER_OLD} can_drop`], gone: [undrop('acme › raw › old', 21)] },
			{ deny: [`namespace ${STAGING} can_delete`], gone: [undrop('acme › staging', 22)] },
		],
	},
	{
		place: 'a namespace’s page',
		path: '/projects/acme/namespaces/acme%24raw',
		routes: {
			'POST /management/v1/namespace/acme%24raw/policy/describe': {
				kind: 'namespace',
				id: 'acme$raw',
				set: false,
			},
		},
		refusals: [
			{ deny: ['can_create_table'], gone: buttons('Declare table') },
			{ deny: ['can_delete'], gone: buttons('Set policy') },
			{ deny: ['can_label'], gone: buttons('Add label', 'Remove label pii') },
		],
	},
	{
		place: 'the Tables list',
		path: '/projects/acme/tables',
		refusals: [{ deny: ['can_create_table'], gone: buttons('Declare table') }],
	},
	{
		place: 'a table’s page',
		path: `/projects/acme/tables/${ORDERS}`,
		routes: TABLE_ROUTES,
		refusals: [
			{ deny: ['can_label'], gone: buttons('Add label', 'Remove label pii') },
			{
				deny: [
					'can_write_data',
					'can_classify',
					'can_drop',
					'can_deregister',
					'can_set_protection',
				],
				gone: buttons('Settings'),
			},
		],
	},
	{
		place: 'a table’s Settings menu',
		path: `/projects/acme/tables/${ORDERS}`,
		routes: TABLE_ROUTES,
		open: openSettings,
		refusals: [
			{ deny: ['can_write_data'], gone: ROW_WRITES },
			{ deny: ['can_write_data', 'can_classify'], gone: [...ROW_WRITES, ...items('Properties…')] },
			{ deny: ['can_drop'], gone: items('Maintenance policy…') },
			{
				deny: ['can_drop', 'can_deregister', 'can_set_protection'],
				gone: items('Maintenance policy…', 'Rename, protect or drop…'),
			},
		],
	},
	{
		place: 'a table’s rename, protection and drop',
		path: `/projects/acme/tables/${ORDERS}`,
		routes: TABLE_ROUTES,
		open: openDanger,
		refusals: [
			{ deny: ['can_drop'], gone: buttons('Rename', 'Drop table') },
			{ deny: ['namespace acme$raw can_create_table'], gone: buttons('Rename') },
			{ deny: ['can_deregister'], gone: buttons('Deregister') },
			{ deny: ['can_set_protection'], gone: [['switch', 'Protected from a drop']] },
		],
	},
	{
		place: 'a table’s versions',
		path: `/projects/acme/tables/${ORDERS}?tab=versions&version=2`,
		routes: TABLE_ROUTES,
		refusals: [
			{ deny: ['can_create_branch'], gone: buttons('Create branch') },
			{ deny: ['can_create_tag'], gone: buttons('Create tag', 'Tag v2') },
			{ deny: ['can_update_tag'], gone: buttons('Move tag blessed') },
			{
				deny: ['can_drop'],
				gone: buttons('Delete branch dev', 'Restore branch work', 'Delete tag blessed'),
			},
			{ deny: ['can_restore'], gone: buttons('Restore v2') },
		],
	},
	{
		place: 'a table that is only declared',
		path: `/projects/acme/tables/${FRESH}`,
		routes: {
			[`POST /v1/table/${FRESH}/describe`]: { location: 's3://acme/fresh', is_only_declared: true },
		},
		refusals: [
			{ deny: ['namespace acme$raw can_create_table'], gone: buttons('Write first rows') },
		],
	},
	{
		place: 'a dropped table',
		path: `/projects/acme/tables/${OLD}`,
		routes: {
			[`POST /v1/table/${OLD}/describe`]: { status: 404, body: { detail: 'Table not found' } },
			[`GET /management/v1/table/${OLD}/tasks`]: {
				trash: [dropped('table', 'acme$raw$old', FIRST_OLD, 20)],
			},
		},
		refusals: [{ deny: [`table ${FIRST_OLD} can_drop`], gone: buttons('Undrop this table') }],
	},
];

const relationOf = (denied: string): string => denied.split(' ').at(-1) ?? denied;

/** The catalog's answer that decides one of the denied rights. */
const judged = (page: Page, deny: readonly string[]) =>
	page.waitForResponse(async (response) => {
		if (!response.url().endsWith('/management/v1/access/my-permissions')) return false;
		const body = (await response.json()) as { results?: { permissions: object }[] };
		return (body.results ?? []).some(({ permissions }) =>
			deny.some((denied) => relationOf(denied) in permissions),
		);
	});

test.use({ timezoneId: 'UTC' });

let token: string;
const set = (page: Page, door: string, data: Record<string, unknown>) =>
	page.request.post(`${MOCK_CATALOG}/__mock/${door}`, { data: { bearer: token, ...data } });

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await set(page, 'labels', LABELS);
	await set(page, 'seed', {
		routes: { 'GET /management/v1/tables': { tables: ['acme$raw$orders'] } },
	});
});

for (const { place, path, routes = {}, open, refusals } of PLACES) {
	test(`${place} offers each write to a reader whom the catalog lets make it, and to no other`, async ({
		page,
	}) => {
		const at = ([role, name]: Control): Locator =>
			page.getByRole(role, { name, exact: true }).first();
		const controls = refusals.flatMap(({ gone }) => gone);

		await set(page, 'seed', { routes });
		await page.goto(path);
		await open?.(page);
		for (const control of controls) await expect(at(control)).toBeVisible();

		for (const { deny, gone } of refusals) {
			await set(page, 'permissions', { deny });
			const answered = judged(page, deny);
			await page.goto(path);
			await open?.(page);
			await answered;
			await page.waitForLoadState('networkidle');
			const refused = new Set(gone.map(String));
			for (const control of controls)
				if (!refused.has(String(control))) await expect(at(control)).toBeVisible();
			for (const control of gone) await expect(at(control)).toHaveCount(0);
		}
	});
}

test('a writer changes a column’s properties but not what classifies it, and a classifier only that', async ({
	page,
}) => {
	await set(page, 'seed', { routes: TABLE_ROUTES });
	const open = async (deny: string): Promise<Locator> => {
		await set(page, 'permissions', { deny: [deny] });
		await page.goto(`/projects/acme/tables/${ORDERS}`);
		await openSettings(page);
		await page.getByRole('menuitem', { name: 'Properties…' }).click();
		const panel = page.getByRole('dialog', { name: 'Properties' });
		await panel.getByLabel('Column for properties').click();
		await page.getByRole('option', { name: 'id', exact: true }).click();
		await expect(panel).toContainText('unit=count');
		return panel;
	};
	const removal = (panel: Locator, key: string) =>
		panel.getByRole('button', { name: `Delete column property ${key}` });
	const expectSettable = async (panel: Locator, key: string, settable: boolean): Promise<void> => {
		await panel.getByLabel('Column property key').fill(key);
		await expect(panel.getByRole('button', { name: 'Set', exact: true })).toBeEnabled({
			enabled: settable,
		});
	};

	const writer = await open('can_classify');
	await expect(writer.getByLabel('Table description')).toBeVisible();
	await expect(removal(writer, 'unit')).toBeVisible();
	await expect(removal(writer, 'rask.classification')).toHaveCount(0);
	await expectSettable(writer, 'unit', true);
	await expectSettable(writer, 'rask.classification', false);

	const classifier = await open('can_write_data');
	await expect(classifier.getByLabel('Table description')).toHaveCount(0);
	await expect(removal(classifier, 'unit')).toHaveCount(0);
	await expect(removal(classifier, 'rask.classification')).toBeVisible();
	await expectSettable(classifier, 'unit', false);
	await expectSettable(classifier, 'rask.classification', true);
});

// The catalog lets the reader do everything here, and refuses it for the warehouse's state.
test('what lies in a deactivated warehouse says so, and is offered no write', async ({ page }) => {
	const refused = {
		status: 403,
		body: { detail: "warehouse 'acme' is deactivated (quarantined)" },
	};
	await set(page, 'seed', {
		routes: {
			'GET /management/v1/projects/acme': {
				project: 'acme',
				warehouses: [{ id: 'acme', bucket: 'acme', status: 'deactivated' }],
				admins: [],
			},
			'GET /management/v1/warehouses/acme': {
				status: 200,
				body: { ...WAREHOUSE, status: 'deactivated' },
			},
			'GET /management/v1/warehouses/acme/trash': {
				objects: [dropped('table', 'acme$raw$old', FIRST_OLD, 20)],
			},
			'GET /v1/namespace/acme/list': refused,
			'POST /v1/namespace/acme%24raw/describe': refused,
			[`POST /v1/table/${ORDERS}/describe`]: refused,
		},
	});
	const main = page.getByRole('main');
	const notice = page.getByTestId('warehouse-deactivated');
	const visit = async (path: string): Promise<void> => {
		await page.goto(`/projects/acme${path}`);
		await page.waitForLoadState('networkidle');
	};

	for (const path of ['/namespaces/acme%24raw', `/tables/${ORDERS}`]) {
		await visit(path);
		await expect(notice).toContainText('Warehouse acme is deactivated');
		await expect(main).not.toContainText('that you can see');
	}

	await visit('/warehouses/acme');
	await expect(notice).toBeVisible();
	await expect(main.getByRole('cell', { name: 'acme › raw › old' })).toBeVisible();
	await expect(main.getByRole('button', { name: /^Undrop/ })).toHaveCount(0);

	await visit('/namespaces');
	await expect(main.getByRole('link', { name: 'raw', exact: true })).toBeVisible();
	await expect(main.getByRole('button', { name: /^Drop namespace/ })).toHaveCount(0);
	await expect(main.getByRole('button', { name: 'New namespace' })).toHaveCount(0);

	await visit('/tables');
	await expect(main.getByRole('link', { name: 'orders', exact: true })).toBeVisible();
	await expect(main.getByRole('button', { name: 'Declare table' })).toHaveCount(0);
});
