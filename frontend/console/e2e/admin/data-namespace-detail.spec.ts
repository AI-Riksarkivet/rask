import { expect, test, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { accessGraph, expectPerson, giveAccess, peopleOn } from '../access-page';
import { openSettings } from '../page-settings';
import { cellUnder } from '../table-cell';
import { tableSize } from '../table-figures';
import { warehouse } from '../warehouse';

// A namespace's page: its tables, its maintenance policy and its grants. The writes must reach the namespace's paths and
// never a table's.

type Body = Record<string, unknown>;

const TABLES = {
	tables: ['bronze$events', 'gold$catalog', 'gold$deep$vectors', 'gold$metrics'],
};

const POLICY = {
	kind: 'namespace',
	id: 'gold',
	set: true,
	compact_enabled: true,
	retention_days: 14,
	retain_versions: 5,
};

const GOLD_ACCESS = '/management/v1/namespace/gold/access';

/** What the catalog lists for the namespace: alice, who owns it, and those who read it. */
const acl = (...readers: string[]): Body => ({
	object: 'namespace:gold',
	grants: [
		{ relation: 'can_get_metadata', users: ['user:alice', ...readers] },
		{ relation: 'can_be_notified', users: ['user:alice', ...readers] },
		{ relation: 'can_create_materialized_view', users: ['user:alice'] },
		{ relation: 'can_delete', users: ['user:alice'] },
		{ relation: 'can_grant_reader', users: ['user:alice'] },
	],
});

/** What the signed-in person may do. The page shows its actions from this. */
const MY_PERMISSIONS = {
	object: 'namespace:gold',
	subject: 'user:alice',
	// `can_grant_reader` allows a grant of that level alone; `can_revoke_grant` allows a revoke of every level.
	permissions: {
		can_get_metadata: true,
		can_grant_reader: true,
		can_revoke_grant: true,
	},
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
		'GET /management/v1/tables': TABLES,
		'POST /management/v1/namespace/gold/policy/describe': POLICY,
		'POST /management/v1/namespace/gold/policy/set': { ...POLICY, retention_days: 30 },
		'POST /management/v1/namespace/gold/policy/delete': {
			status: 200,
			body: { status: 'deleted', kind: 'namespace', id: 'gold' },
		},
		[`POST ${GOLD_ACCESS}/list`]: acl(),
		[`POST ${GOLD_ACCESS}/my-permissions`]: MY_PERMISSIONS,
	});
});

test('renders the header, table roster, and policy chips from the mocked list + policy', async ({
	page,
}) => {
	await seed(page, {
		'GET /v1/namespace/gold/list': { namespaces: ['deep'] },
		'GET /management/v1/table/gold%24catalog/size': tableSize(2048),
		'GET /management/v1/table/gold%24catalog/history?limit=1': {
			table: 'gold$catalog',
			versions: [{ version: 1, rows: 1200, timestamp: '2023-12-01T10:00:00Z' }],
		},
	});
	await page.goto('/projects/acme/namespaces/gold');
	await expect(page.getByRole('heading', { name: 'gold', exact: true })).toBeVisible();
	// Two tables of its own and one in the namespace `deep`.
	await expect(page.getByTestId('namespace-count')).toHaveText('3 tables');
	const main = page.locator('#main-content');
	await expect(await cellUnder(page, 'deep', 'Tables, nested included')).toHaveText('1');
	const catalog = page.getByRole('cell').getByRole('link', { name: 'catalog', exact: true });
	await expect(catalog).toHaveAttribute('href', '/projects/acme/tables/gold%24catalog');
	await expect(await cellUnder(page, catalog, 'Rows')).toHaveText('1,200');
	await expect(await cellUnder(page, catalog, 'Size')).toHaveText('2 KiB');
	// `events` is a table of `bronze`.
	await expect(main.getByRole('link', { name: 'events', exact: true })).toHaveCount(0);
	await expect(page.getByText('Keep 14 days', { exact: true })).toBeVisible();
	await expect(page.getByText('Keep the newest 5', { exact: true })).toBeVisible();
});

test('a namespace offers only the levels the reader may give, and gives one at its own door', async ({
	page,
}) => {
	await seed(page, {
		// `classifier` is given together with `describer`, which this reader may not give.
		[`POST ${GOLD_ACCESS}/my-permissions`]: {
			...MY_PERMISSIONS,
			permissions: { ...MY_PERMISSIONS.permissions, can_grant_classifier: true },
		},
		[`POST ${GOLD_ACCESS}/grant`]: {
			object: 'namespace:gold',
			user: 'user:dex~bob',
			relation: 'reader',
			granted: true,
			changed: true,
		},
	});
	await page.goto('/projects/acme/namespaces/gold');
	await page.getByRole('tab', { name: 'access' }).click();
	await page.getByRole('button', { name: 'Give access', exact: true }).click();
	const dialog = page.getByRole('dialog', { name: 'Give access to namespace gold' });
	await expect(dialog.locator('[data-slot="radio-group"] label')).toHaveText([/^\s*Reader/]);
	await expect(dialog.getByRole('button', { name: /more levels?$/ })).toHaveCount(0);
	await dialog.getByRole('button', { name: 'Cancel' }).click();
	await expect(dialog).toHaveCount(0);

	await seed(page, {
		[`POST ${GOLD_ACCESS}/list`]: acl('user:dex~bob'),
		[`POST ${GOLD_ACCESS}/graph`]: accessGraph('namespace:gold', [
			{ source: 'user:dex~bob', target: 'namespace:gold', relation: 'reader' },
		]),
	});
	await giveAccess(page, { who: 'dex~bob', level: 'Reader' });
	await expect(page.getByTestId('access-outcome')).toHaveText(
		'dex~bob is now a reader of this namespace.',
	);
	await expectPerson(peopleOn(page, 'namespace'), 'dex~bob', {
		can: ['See', 'Read'],
		through: 'Reader of this namespace',
	});
	const given = (await calls(page)).filter((c) => String(c['path']).endsWith('/access/grant'));
	expect(given).toMatchObject([
		{ path: `${GOLD_ACCESS}/grant`, body: { user: 'dex~bob', relation: 'reader' } },
	]);
});

test('editing the policy posts the drafted bounds to the namespace policy route', async ({
	page,
}) => {
	await page.goto('/projects/acme/namespaces/gold');
	const panel = await openSettings(page, 'Maintenance');
	await panel.getByRole('button', { name: 'Edit', exact: true }).click();
	// The page reads the policy again after the write.
	await seed(page, {
		'POST /management/v1/namespace/gold/policy/describe': { ...POLICY, retention_days: 30 },
	});
	await page.getByLabel('Keep old versions for (days)').fill('30');
	await page.getByRole('button', { name: 'Save policy' }).click();
	await expect
		.poll(async () => await callTo(page, '/management/v1/namespace/gold/policy/set'))
		.toMatchObject({
			method: 'POST',
			body: { compact_enabled: true, retention_days: 30, retain_versions: 5 },
		});
	// Longer than the default 5 s, because this waits for the write and for the read after it.
	await expect(panel.getByText('Keep 30 days', { exact: true })).toBeVisible({
		timeout: 15_000,
	});
});

test('a person removes a namespace’s policy, and reads whose policy applies then', async ({
	page,
}) => {
	await page.goto('/projects/acme/namespaces/gold');
	const panel = await openSettings(page, 'Maintenance');
	await expect(panel.getByText('Keep 14 days', { exact: true })).toBeVisible();
	// Without a policy the catalog answers `set: false`, which is no error.
	await seed(page, {
		'POST /management/v1/namespace/gold/policy/describe': {
			kind: 'namespace',
			id: 'gold',
			set: false,
		},
	});
	await panel.getByRole('button', { name: 'Remove', exact: true }).click();
	const question = page.getByRole('alertdialog', {
		name: 'Remove the maintenance policy of namespace gold?',
	});
	await expect(question).toContainText('They can delete old versions that this policy keeps.');
	expect(await callTo(page, '/management/v1/namespace/gold/policy/delete')).toBeUndefined();
	await question.getByRole('button', { name: 'Remove' }).click();
	await expect
		.poll(async () => await callTo(page, '/management/v1/namespace/gold/policy/delete'))
		.toMatchObject({ method: 'POST' });
	await expect(panel.getByText(/^No policy here\./)).toBeVisible({
		timeout: 15_000,
	});
});

test('a refused policy write says who may change the policy', async ({ page }) => {
	await seed(page, {
		'POST /management/v1/namespace/gold/policy/set': { status: 403, body: { detail: 'forbidden' } },
	});
	await page.goto('/projects/acme/namespaces/gold');
	const panel = await openSettings(page, 'Maintenance');
	await panel.getByRole('button', { name: 'Edit', exact: true }).click();
	await page.getByRole('button', { name: 'Save policy' }).click();
	await expect(
		page.getByText('You may not change this policy: only a modifier or an owner of it may.'),
	).toBeVisible();
});

test('a settings panel asks before something typed is lost, by closing it or by leaving the page, and closes at once on nothing typed', async ({
	page,
}) => {
	await page.goto('/projects/acme/namespaces/gold');
	const pages = page.getByRole('navigation', { name: 'Pages' });
	await pages.getByRole('link', { name: 'Overview', exact: true }).click();
	await expect(page).toHaveURL(/\/projects\/acme$/);
	await page.goBack();
	const panel = await openSettings(page, 'Maintenance');
	await page.keyboard.press('Escape');
	await expect(panel).toHaveCount(0);

	await openSettings(page, 'Maintenance');
	await panel.getByRole('button', { name: 'Edit', exact: true }).click();
	const days = panel.getByLabel('Keep old versions for (days)');
	await days.fill('99');
	await panel.getByRole('button', { name: 'Close' }).click();
	const question = page.getByRole('alertdialog', { name: 'Leave without saving?' });
	await question.getByRole('button', { name: 'Cancel' }).click();
	await expect(days).toHaveValue('99');
	await page.keyboard.press('Escape');
	await question.getByRole('button', { name: 'Leave' }).click();
	await expect(panel).toHaveCount(0);

	await openSettings(page, 'Maintenance');
	await panel.getByRole('button', { name: 'Edit', exact: true }).click();
	await days.fill('98');
	await page.goForward();
	await expect(question).toBeVisible();
	await question.getByRole('button', { name: 'Cancel' }).click();
	await expect(days).toHaveValue('98');
	await expect(page).toHaveURL(/\/namespaces\/gold$/);
	await page.goForward();
	await question.getByRole('button', { name: 'Leave' }).click();
	await expect(page).toHaveURL(/\/projects\/acme$/);
	await expect(panel).toHaveCount(0);
	expect(await callTo(page, '/management/v1/namespace/gold/policy/set')).toBeUndefined();
});

// A grant on one table also lets its holder see every namespace above that table, so such a reader can open this page.
test('someone who may only see the namespace is told what they can do there, and is offered no change', async ({
	page,
}) => {
	const refused = { status: 403, body: { detail: 'forbidden' } };
	await seed(page, {
		[`POST ${GOLD_ACCESS}/list`]: refused,
		[`POST ${GOLD_ACCESS}/graph`]: refused,
		[`POST ${GOLD_ACCESS}/my-permissions`]: {
			object: 'namespace:gold',
			subject: 'user:ivan',
			permissions: { can_get_metadata: true },
		},
	});
	await page.goto('/projects/acme/namespaces/gold');
	await page.getByRole('tab', { name: 'access' }).click();
	const access = page.getByTestId('access-grants');
	await expect(access).toContainText(
		'You can see this namespace. Who can reach it is for its owners and grant managers to see.',
	);
	await expect(page.getByTestId('access-no-change')).toHaveText(
		'You cannot change who can reach this namespace: its grant managers can.',
	);
	await expect(access.getByRole('table')).toHaveCount(0);
	await expect(access.getByRole('button', { name: 'Give access' })).toHaveCount(0);
});

test('a namespace under managed access says that owning what is in it gives nobody the right to give access', async ({
	page,
}) => {
	for (const managed of [true, false]) {
		await seed(page, {
			'POST /management/v1/namespace/gold/managed-access/describe': {
				object: 'namespace:gold',
				managed_access: managed,
			},
		});
		await page.goto('/projects/acme/namespaces/gold?tab=access');
		await expect(peopleOn(page, 'namespace')).toBeVisible();
		await expect(
			page.getByText('owning something in this namespace does not let anybody give access to it.'),
		).toHaveCount(managed ? 1 : 0);
	}
});

test('a dropped namespace says who dropped it and until when it can be restored, reads none of its governance, and is restored from there', async ({
	page,
}) => {
	const uuid = '5e883388-5ab8-46ff-b835-7d29bf4a72f6';
	await seed(page, {
		'POST /v1/namespace/gone/describe': { status: 404, body: { detail: 'namespace not found' } },
		// Dropped twice; the page must name the newer drop.
		'GET /management/v1/namespace/gone/tasks': [
			{
				kind: 'namespace',
				id: 'gone',
				uuid: '0b1f9c2e-0000-4000-8000-000000000001',
				location: 's3://acme-bucket/gone-old',
				dropped_by: 'user:dex~older-dropper',
				dropped_at: '2025-11-10T08:00:00Z',
				expires_at: '2035-01-04T09:00:00Z',
			},
			{
				kind: 'namespace',
				id: 'gone',
				uuid,
				location: 's3://acme-bucket/gone',
				dropped_by: 'user:dex~08a8684b-db88-4b73-90a9-3cd1661f5466',
				dropped_at: '2025-11-11T19:31:00Z',
				expires_at: '2035-01-05T14:12:00Z',
			},
		],
		[`POST /management/v1/namespace/gone/undrop?uuid=${uuid}`]: { properties: {} },
	});
	const sent: string[] = [];
	page.on('request', (req) => sent.push(new URL(req.url()).pathname));
	await page.goto('/projects/acme/namespaces/gone');
	const dropped = page.getByTestId('dropped-namespace');
	await expect(dropped.getByRole('heading')).toHaveText(
		/^This namespace was dropped, and can be restored until 5 Jan 2035, 14:12 \(in [\d,]+ days\)$/,
	);
	await expect(dropped).toContainText('dex~08a8684b-db88-4b73-90a9-3cd1661f5466');
	await expect(dropped).toContainText('dropped it on 11 Nov 2025, 19:31.');
	await expect(dropped).not.toContainText('older-dropper');
	expect(sent.filter((p) => /namespace\/gone\/(policy|access|managed-access)/.test(p))).toEqual([]);

	await seed(page, { 'POST /v1/namespace/gone/describe': { properties: {} } });
	await dropped.getByRole('button', { name: 'Restore this namespace' }).click();
	await expect(page.getByText('Restored gone', { exact: true })).toBeVisible();
	await expect(dropped).toHaveCount(0);
	await expect(page.getByRole('heading', { name: 'Tables', exact: true })).toBeVisible();
});

test('a namespace lists what was dropped from it, by its path inside it', async ({ page }) => {
	await seed(page, {
		'GET /management/v1/warehouses/gold/trash?namespace=gold%24deep': {
			objects: [
				{
					kind: 'table',
					id: 'gold$deep$older$scans',
					uuid: '0b1f9c2e-0000-4000-8000-000000000003',
					location: 's3://acme-bucket/scans',
					dropped_by: 'user:alice',
					dropped_at: '2025-11-11T19:31:00Z',
					expires_at: '2035-01-05T14:12:00Z',
				},
			],
		},
	});
	await page.goto('/projects/acme/namespaces/gold%24deep');
	const trash = page.getByRole('table', { name: 'Dropped from this namespace' });
	await expect(trash.getByRole('cell', { name: 'older › scans', exact: true })).toBeVisible();
	// A namespace without any draws no such list.
	await page.goto('/projects/acme/namespaces/gold');
	await expect(page.getByRole('heading', { name: 'Tables', exact: true })).toBeVisible();
	await page.waitForLoadState('networkidle');
	await expect(page.getByRole('heading', { name: 'Dropped from this namespace' })).toHaveCount(0);
});

test('a namespace, table or warehouse the catalog refuses is one the reader cannot see, and its page describes none', async ({
	page,
}) => {
	// The catalog answers 403 for an object that does not exist too, so the page must not say that it exists.
	await seed(page, {
		'POST /v1/namespace/gone/describe': {
			status: 403,
			body: { detail: 'can_get_metadata required on namespace:gone' },
		},
		'POST /v1/table/gone%24t/describe': {
			status: 403,
			body: { detail: 'can_get_metadata required on table:gone$t' },
		},
		'GET /management/v1/warehouses/gone-wh': {
			status: 403,
			body: { detail: 'can_get_metadata required on warehouse:gone-wh' },
		},
		'GET /management/v1/warehouses/never-wh': {
			status: 404,
			body: { detail: 'warehouse not found: never-wh' },
		},
	});
	const sent: string[] = [];
	page.on('request', (req) => sent.push(new URL(req.url()).pathname));
	await page.goto('/projects/acme/namespaces/gone');
	await expect(page.getByTestId('namespace-not-visible')).toContainText(
		'No namespace gone that you can see',
	);
	await expect(page.getByText(/Denied/)).toHaveCount(0);
	await expect(page.getByText(/^\d+ tables?$/)).toHaveCount(0);
	expect(sent.filter((p) => /namespace\/gone\/(policy|access|managed-access)/.test(p))).toEqual([]);

	await page.goto(`/projects/acme/tables/${encodeURIComponent('gone$t')}`);
	await expect(page.getByTestId('table-not-visible')).toContainText(
		'No table gone$t that you can see: it does not exist, or you hold no grant on it.',
	);
	await page.goto('/projects/acme/warehouses/gone-wh');
	await expect(page.getByTestId('warehouse-not-visible')).toContainText(
		'No warehouse gone-wh that you can see: it does not exist, or you hold no grant on it.',
	);
	// The same words for a 404 as for a 403, so that they do not tell whether the warehouse exists.
	await page.goto('/projects/acme/warehouses/never-wh');
	await expect(page.getByTestId('warehouse-not-visible')).toContainText(
		'No warehouse never-wh that you can see: it does not exist, or you hold no grant on it.',
	);
});

test('a page of an object the reader cannot see links only to its ancestors that exist', async ({
	page,
}) => {
	// The project and the warehouse exist; the two namespaces below them do not.
	await seed(page, {
		'GET /management/v1/projects/acme': {
			project: 'acme',
			warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
			admins: [],
		},
		'GET /management/v1/warehouses/acme-wh': warehouse('acme-wh', { bucket: 'acme-bucket' }),
		'POST /v1/namespace/acme-wh/describe': { properties: {} },
		'POST /v1/namespace/acme-wh%24raw/describe': {
			status: 404,
			body: { detail: 'namespace not found: acme-wh$raw' },
		},
		'POST /v1/namespace/acme-wh%24raw%24gone/describe': {
			status: 404,
			body: { detail: 'namespace not found: acme-wh$raw$gone' },
		},
		'GET /management/v1/projects/nope': { status: 404, body: { detail: 'project not found' } },
		'GET /management/v1/warehouses/lost-wh': {
			status: 404,
			body: { detail: 'warehouse not found: lost-wh' },
		},
	});
	await page.goto('/projects/acme/namespaces/acme-wh%24raw%24gone');
	const next = page.getByRole('navigation', { name: 'Where to go next' });
	await expect(next.getByRole('link', { name: 'acme', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme',
	);
	await expect(next.getByRole('link', { name: 'acme-wh', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme/warehouses/acme-wh',
	);
	await expect(next.getByRole('link')).toHaveCount(2);
	// The breadcrumb shows a level that does not exist as text and links the two that do.
	const trail = page.getByRole('navigation', { name: 'Breadcrumb' });
	await expect(trail.getByRole('link', { name: 'acme-wh', exact: true })).toBeVisible();
	await expect(trail.getByText('raw', { exact: true })).toBeVisible();
	await expect(trail.getByRole('link', { name: 'raw', exact: true })).toHaveCount(0);

	// Here the project does not exist either, so there is nothing to link to.
	await page.goto('/projects/nope/warehouses/lost-wh');
	await expect(page.getByTestId('warehouse-not-visible')).toBeVisible();
	await expect(page.getByRole('navigation', { name: 'Where to go next' })).toHaveCount(0);
});
