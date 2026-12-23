import { expect, test, type Locator, type Page, type Route } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { tableStats } from '../table-stats';

// A table's page and its writes, against the mock catalog. The mock records each bearer's requests, and the tests check
// them there. Only the row insert is answered with `page.route`.

const json = (route: Route, body: unknown, status = 200) =>
	route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

type Body = Record<string, unknown>;

const TABLE = 'db1%24t'; // the id as it reaches the catalog: encodeURIComponent('db1$t')

/** The console's write timeout (`WRITE_TIMEOUT_MS`, `src/lib/api/client.ts`), and a wait past a poll's 8 s inside it. */
const WRITE_TIMEOUT_MS = 120_000;
const PAST_A_POLLS_TIMEOUT_MS = 30_000;

const DESCRIBE = {
	version: 3,
	location: 's3://lance-catalog/db1$t',
	schema: {
		fields: [{ name: 'id', type: { type: 'int64' }, nullable: false, metadata: { unit: 'count' } }],
	},
	// One property of the table's own, and the catalog's reserved keys, which a save must not send back.
	metadata: {
		owner: 'data-eng',
		'rask.data_storage_version': '2.2',
		'rask.stable_row_ids': 'true',
	},
};

/** The reads behind the page. Only `describe` is required. */
const DETAIL_ROUTES: Record<string, unknown> = {
	[`POST /v1/table/${TABLE}/describe`]: DESCRIBE,
	[`POST /v1/table/${TABLE}/stats`]: tableStats(100, 2048, 1),
	[`POST /v1/table/${TABLE}/tags/list`]: { tags: { blessed: { version: 2, manifestSize: 512 } } },
	[`POST /v1/table/${TABLE}/branches/list`]: {
		branches: {
			main: { createAt: 1_700_000_000, manifestSize: 512, parentVersion: 0 },
			dev: { createAt: 1_700_000_100, manifestSize: 1024, parentVersion: 1 },
		},
	},
	[`POST /v1/table/${TABLE}/index/list`]: {
		indexes: [
			{
				index_name: 'id_idx',
				index_uuid: '5b0f7a52-0000-4000-8000-000000000001',
				columns: ['id'],
				index_type: 'BTREE',
				status: 'SUCCEEDED',
			},
		],
	},
	// No maintenance has run and none is due.
	[`GET /management/v1/table/${TABLE}/tasks`]: { trash: [] },
	[`GET /management/v1/maintenance/due`]: { tables: [], page_token: null },
	[`GET /management/v1/table/${TABLE}/protection`]: { id: 'db1$t', protected: false, set_by: null },
	[`POST /management/v1/table/${TABLE}/policy/describe`]: {
		kind: 'table',
		id: decodeURIComponent(TABLE),
		set: true,
		retention_days: 7,
		retain_versions: 5,
		compact_enabled: true,
		target_rows_per_fragment: 1048576,
		effective: {
			kind: 'table',
			id: decodeURIComponent(TABLE),
			retention_days: 7,
			retain_versions: 5,
			cleanup_enabled: true,
			compact_enabled: true,
			optimize_indices_enabled: true,
			target_rows_per_fragment: 1048576,
		},
	},
};

/** The commit log. Its newest version must equal `describe`'s, or a restore is refused as out of date. */
const HISTORY = {
	table: 'db1$t',
	versions: [
		{
			version: 3,
			timestamp: '2023-11-14T22:16:40+00:00',
			operation: 'Append',
			author: 'dex~alice',
			job: 'load-orders',
			job_namespace: 'pipelines',
			run_id: '0198c3a1-0000-7000-8000-000000000003',
		},
		{ version: 2, timestamp: '2023-11-14T22:15:00+00:00', operation: 'Append' },
		{ version: 1, timestamp: '2023-11-14T22:13:20+00:00', operation: 'Overwrite' },
	],
};

const WRITE_ROUTES: Record<string, unknown> = {
	[`POST /v1/table/${TABLE}/tags/create`]: {},
	[`POST /v1/table/${TABLE}/tags/delete`]: {},
	[`POST /v1/table/${TABLE}/tags/update`]: {},
	[`POST /v1/table/${TABLE}/branches/create`]: {},
	[`POST /v1/table/${TABLE}/branches/delete`]: {},
	[`POST /v1/table/${TABLE}/restore`]: {},
	[`POST /v1/table/${TABLE}/index/id_idx/drop`]: { transaction_id: 'ix2' },
	[`POST /management/v1/table/${TABLE}/maintenance/preview`]: {
		current_version: 3,
		total_versions: 3,
		eligible_versions: [1],
		protected_tags: { blessed: 2 },
		retention_days: null,
		retain_versions: 2,
	},
	[`POST /management/v1/table/${TABLE}/maintenance/run`]: {
		ok: true,
		old_versions_removed: 1,
		bytes_removed: 512,
	},
	[`POST /v1/table/${TABLE}/add_columns`]: { version: 4 },
	[`POST /v1/table/${TABLE}/alter_columns`]: { version: 4 },
	[`POST /v1/table/${TABLE}/drop_columns`]: { version: 4 },
	[`POST /v1/table/${TABLE}/update_field_metadata`]: { version: 4 },
	[`POST /v1/table/${TABLE}/schema_metadata/update`]: { version: 4 },
	[`POST /v1/table/${TABLE}/drop`]: { id: ['db1', 't'] },
	[`POST /v1/table/${TABLE}/deregister`]: {
		id: ['db1', 't'],
		location: 's3://lance-catalog/db1$t',
	},
	[`POST /v1/table/${TABLE}/rename`]: {},
	[`POST /v1/table/${TABLE}/update`]: { updated_rows: 2, version: 4 },
	[`POST /v1/table/${TABLE}/delete`]: { version: 5 },
};

const RENAMED_ROUTES: Record<string, unknown> = {
	'POST /v1/table/db1%24t2/describe': { ...DESCRIBE, location: 's3://lance-catalog/db1$t2' },
	'POST /v1/table/db1%24t2/stats': tableStats(100, 2048),
	'POST /v1/table/db1%24t2/tags/list': { tags: {} },
	'POST /v1/table/db1%24t2/branches/list': { branches: {} },
	'POST /v1/table/db1%24t2/index/list': { indexes: [] },
	'POST /management/v1/table/db1%24t2/policy/describe': { kind: 'table', id: 'db1$t2', set: false },
};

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

/** The first request to `path`, or `undefined` when none was sent. */
const callTo = async (page: Page, path: string): Promise<Body | undefined> =>
	(await calls(page)).find((c) => c.path === path);

const bodyOf = async (page: Page, path: string): Promise<unknown> =>
	(await callTo(page, path))?.body;

test.use({ timezoneId: 'UTC' });

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await seed(page, {
		...DETAIL_ROUTES,
		...WRITE_ROUTES,
		'GET /management/v1/tables': { tables: ['db1$t', 'db1$other'] },
		[`GET /management/v1/table/${TABLE}/history`]: HISTORY,
	});
});

/** Opens a panel from the table's Settings menu; it has the name of the menu item. */
async function openSetting(page: Page, item: string): Promise<Locator> {
	await page.getByRole('button', { name: 'Settings' }).click();
	await page.getByRole('menuitem', { name: `${item}…` }).click();
	return page.getByRole('dialog', { name: item });
}

async function openHistory(page: Page): Promise<void> {
	await page.getByRole('tab', { name: 'versions' }).click();
	await expect(page.getByRole('region', { name: 'Commit log' })).toBeVisible();
}

test('the commit log lists every version newest-first, with branches and tags', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await expect(page.getByRole('heading', { name: 'db1 › t' })).toBeVisible();
	// Only the open tab's panel is on the page, so only that tab may have `aria-controls`.
	for (const tab of await page.getByRole('tab').all()) {
		const panel = await tab.getAttribute('aria-controls');
		if (panel !== null) await expect(page.locator(`[id="${panel}"]`)).toHaveCount(1);
	}
	await expect(page.getByText('Versions, branches & tags')).toHaveCount(0);
	await openHistory(page);
	const section = page.getByRole('region', { name: 'Commit log' });
	const log = section.getByTestId('commit-log');
	await expect(log.getByRole('row').nth(1)).toContainText('v3');
	await expect(log).toContainText('v1');
	await expect(log.getByRole('row', { name: /v2/ }).first()).toContainText('blessed');
	await expect(section.getByRole('list', { name: 'Branches' })).toContainText('main');
	await expect(section.getByRole('list', { name: 'Tags' })).toContainText(/blessed\s*names v2/);
	// No form is open yet.
	await expect(section.getByRole('textbox', { name: /name/i })).toHaveCount(0);
	await expect(section.getByRole('button', { name: 'Create branch' })).toBeVisible();
	await expect(section.getByRole('button', { name: 'Create tag' })).toBeVisible();
});

test('a person tags the commit they selected', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	await page.getByRole('button', { name: 'Details of v3', exact: true }).click();
	await page.getByTestId('commit-panel').getByRole('button', { name: 'Tag v3' }).click();
	const dialog = page.getByRole('dialog', { name: 'Tag version 3' });
	await dialog.getByLabel('Tag name').fill('release-1');
	await dialog.getByRole('button', { name: 'Create tag' }).click();
	await expect(dialog).toBeHidden();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/tags/create`))
		.toEqual({ tag: 'release-1', version: 3 });
});

test('a restore waits for the version, typed', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	await page.getByRole('button', { name: 'Details of v2', exact: true }).click();
	await page.getByTestId('commit-panel').getByRole('button', { name: 'Restore v2' }).click();
	const dialog = page.getByRole('alertdialog', { name: 'Restore version 2' });
	await expect(dialog).toContainText('A new version is written');
	// Opening the dialog sends nothing.
	expect(await callTo(page, `/v1/table/${TABLE}/restore`)).toBeUndefined();
	await expect(dialog.getByRole('button', { name: 'Restore' })).toBeDisabled();
	await dialog.getByLabel('Type v2 to confirm').fill('v9');
	await expect(dialog.getByRole('button', { name: 'Restore' })).toBeDisabled();
	await dialog.getByLabel('Type v2 to confirm').fill('v2');
	await dialog.getByRole('button', { name: 'Restore' }).click();
	await expect.poll(() => bodyOf(page, `/v1/table/${TABLE}/restore`)).toEqual({ version: 2 });
});

test('an insert the catalog answers too late is not confirmed, and its retry sends the same key', async ({
	page,
}) => {
	// The route below commits every request at once and, like the catalog, answers a repeated idempotency key with the
	// first answer. It holds back that first answer until the console's write timeout has passed on the page's clock.
	await page.clock.install();
	const sent: { key: string | null; bytes: number }[] = [];
	const appended = new Map<string, { num_inserted_rows: number; version: number }>();
	let held: Route | undefined;
	await page.route('**/api/catalog/v1/table/*/insert*', async (route) => {
		const key = route.request().headers()['idempotency-key'] ?? null;
		sent.push({ key, bytes: route.request().postDataBuffer()?.length ?? 0 });
		const answer = appended.get(key ?? '') ?? { num_inserted_rows: 1, version: 4 + appended.size };
		if (key) appended.set(key, answer);
		if (sent.length === 1) {
			held = route;
			return;
		}
		await json(route, answer);
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Add rows');
	await section.getByLabel('Rows to insert').fill('[{ "id": 9, "name": "z" }]');
	await section.getByRole('button', { name: 'Insert' }).click();
	await expect.poll(() => sent.length).toBe(1);

	// A read would have timed out by now; a write is still waited for.
	await page.clock.runFor(PAST_A_POLLS_TIMEOUT_MS);
	await expect(section.getByRole('button', { name: '…' })).toBeVisible();
	await page.clock.runFor(WRITE_TIMEOUT_MS);
	await expect(section).toContainText('Not confirmed');
	await held?.abort().catch(() => undefined);
	await section.getByRole('button', { name: 'Retry' }).click();
	await expect(section).toContainText('Inserted 1 row');

	expect(sent.map((request) => request.bytes > 0)).toEqual([true, true]);
	expect(sent[0]?.key).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
	expect(sent[1]?.key).toBe(sent[0]?.key);
	expect([...appended.values()]).toEqual([{ num_inserted_rows: 1, version: 4 }]);
});

test('drops an index once its name is typed', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Indexes');
	await section.getByRole('button', { name: 'drop index id_idx' }).click();
	const confirm = page.getByRole('alertdialog');
	await expect(confirm.getByRole('button', { name: 'Drop index' })).toBeDisabled();
	expect(await callTo(page, `/v1/table/${TABLE}/index/id_idx/drop`)).toBeUndefined();
	await confirm.getByLabel(/Type .* to confirm/).fill('id_idx');
	await confirm.getByRole('button', { name: 'Drop index' }).click();
	await expect.poll(() => callTo(page, `/v1/table/${TABLE}/index/id_idx/drop`)).toBeDefined();
});

test('a preview lists the versions a clean-up would delete and the tags that protect others', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Maintenance policy');
	const gc = section.getByRole('group', { name: 'Garbage collection' });
	await gc.getByRole('spinbutton', { name: 'keep last' }).fill('2');
	await gc.getByRole('button', { name: 'Preview' }).click();
	await expect(gc).toContainText('1 version reclaimable');
	await expect(gc).toContainText('blessed→v2');
	expect(await bodyOf(page, `/management/v1/table/${TABLE}/maintenance/preview`)).toEqual({
		retention_days: null,
		retain_versions: 2,
	});
});

test('a clean-up of old versions waits for the table’s name, typed', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const gc = (await openSetting(page, 'Maintenance policy')).getByRole('group', {
		name: 'Garbage collection',
	});
	await gc.getByRole('spinbutton', { name: 'keep last' }).fill('2');
	await gc.getByRole('button', { name: 'Preview' }).click();
	await gc.getByRole('button', { name: 'Reclaim now' }).click();
	// Opening the dialog sends nothing.
	expect(await callTo(page, `/management/v1/table/${TABLE}/maintenance/run`)).toBeUndefined();
	const confirm = page.getByRole('alertdialog');
	await expect(confirm.getByRole('button', { name: 'Confirm reclaim' })).toBeDisabled();
	await confirm.getByLabel(/Type .* to confirm/).fill('t');
	await confirm.getByRole('button', { name: 'Confirm reclaim' }).click();
	await expect
		.poll(() => callTo(page, `/management/v1/table/${TABLE}/maintenance/run`))
		.toBeDefined();
	await expect(gc).toContainText('Reclaimed 1 version');
});

test('a bound changed after its preview offers no reclaim until it is previewed again', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const gc = (await openSetting(page, 'Maintenance policy')).getByRole('group', {
		name: 'Garbage collection',
	});
	const keep = gc.getByRole('spinbutton', { name: 'keep last' });
	await keep.fill('10');
	await gc.getByRole('button', { name: 'Preview' }).click();
	await expect(gc.getByRole('button', { name: 'Reclaim now' })).toBeVisible();
	await keep.fill('1');
	// The previewed count belongs to the old bound.
	await expect(gc.getByRole('button', { name: 'Reclaim now' })).toHaveCount(0);
	await expect(gc).not.toContainText('reclaimable');
	await gc.getByRole('button', { name: 'Preview' }).click();
	await expect(gc.getByRole('button', { name: 'Reclaim now' })).toBeVisible();
	await gc.getByRole('button', { name: 'Reclaim now' }).click();
	const confirm = page.getByRole('alertdialog');
	await confirm.getByLabel(/Type .* to confirm/).fill('t');
	await confirm.getByRole('button', { name: 'Confirm reclaim' }).click();
	await expect
		.poll(() => bodyOf(page, `/management/v1/table/${TABLE}/maintenance/run`))
		.toEqual({ retention_days: null, retain_versions: 1 });
});

test('a preview answered after its bound was edited is not shown', async ({ page }) => {
	let release = (): void => {};
	const held = new Promise<void>((resolve) => (release = resolve));
	let arrived = (): void => {};
	const asked = new Promise<void>((resolve) => (arrived = resolve));
	await page.route(/\/maintenance\/preview$/, async (route) => {
		arrived();
		await held;
		await route.continue();
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const gc = (await openSetting(page, 'Maintenance policy')).getByRole('group', {
		name: 'Garbage collection',
	});
	const keep = gc.getByRole('spinbutton', { name: 'keep last' });
	await keep.fill('2');
	await gc.getByRole('button', { name: 'Preview' }).click();
	await asked;
	await keep.fill('1');
	release();
	await expect
		.poll(() => callTo(page, `/management/v1/table/${TABLE}/maintenance/preview`))
		.toBeDefined();
	await expect(gc.getByRole('button', { name: 'Preview' })).toBeEnabled();
	await expect(gc).not.toContainText('reclaimable');
	await expect(gc.getByRole('button', { name: 'Reclaim now' })).toHaveCount(0);
});

test('a table’s maintenance view reads its last pass, what is due and the policy in force', async ({
	page,
}) => {
	await seed(page, {
		[`GET /management/v1/table/${TABLE}/tasks`]: {
			trash: [],
			maintenance: {
				attempted_at: '2026-12-01T10:00:00Z',
				outcome: 'failed',
				failed_at: 'maintain',
				error_class: 'CommitConflict',
				summary: 'The pass did not finish.',
				consecutive_failures: 3,
			},
		},
		[`GET /management/v1/maintenance/due`]: {
			tables: [
				{
					table: decodeURIComponent(TABLE),
					uuid: '00000000-0000-0000-0000-000000000001',
					version: 3,
					evaluated_at: '2026-12-01T09:00:00Z',
					compaction: { candidate_fragments: 12, fragments: 40, tasks: 2 },
					indices: [{ name: 'id_idx', index_type: 'BTREE', segments: 4, unindexed_rows: 500 }],
				},
			],
			page_token: null,
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const health = page.getByRole('region', { name: 'Maintenance' });
	await expect(health.getByTestId('health-last-pass')).toContainText('Failed');
	await expect(health.getByTestId('health-last-pass')).toContainText(
		'Failed while compacting or optimizing (CommitConflict), 3 passes in a row.',
	);
	await expect(health.getByTestId('health-due')).toContainText(
		'Compaction: 12 fragments of 40 to merge, in 2 tasks.',
	);
	await expect(health.getByTestId('health-due')).toContainText('500 rows not yet indexed');
	await expect(health.getByTestId('health-policy')).toContainText(/Rows per fragment\s*1048576/);
	await expect(health.getByTestId('health-policy')).toContainText('7 days and the newest 5');
	// The policy is changed from the Settings menu.
	await expect(health.getByRole('button')).toHaveCount(0);
	const settings = await openSetting(page, 'Maintenance policy');
	await expect(settings.getByRole('button', { name: 'Edit' })).toBeVisible();
});

test('a table that maintenance left alone reads as not fully maintained, with the reason', async ({
	page,
}) => {
	const summary =
		'maintenance declined the table: its manifest carries feature flags maintenance does not support';
	await seed(page, {
		[`GET /management/v1/table/${TABLE}/tasks`]: {
			trash: [],
			maintenance: {
				attempted_at: '2026-12-01T10:00:00Z',
				outcome: 'declined',
				declined_by: 'manifest_flags',
				summary,
				consecutive_failures: 0,
			},
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const pass = page.getByTestId('health-last-pass');
	await expect(pass).toContainText('Not fully maintained');
	await expect(pass).toContainText(summary);
	await expect(pass).not.toContainText(/Failed|Succeeded/);
});

test('a table without a policy of its own shows whose policy governs it, and what that applies', async ({
	page,
}) => {
	await seed(page, {
		[`POST /management/v1/table/${TABLE}/policy/describe`]: {
			kind: 'table',
			id: 'db1$t',
			uuid: '7c1d2e3f-0000-4000-8000-000000000075',
			set: false,
			effective: {
				kind: 'project',
				id: 'acme',
				retention_days: 7,
				cleanup_enabled: false,
				compact_enabled: true,
				optimize_indices_enabled: false,
				compact_interval_hours: 6,
			},
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const inForce = page.getByTestId('health-policy');
	await expect(inForce).toContainText('The policy of project acme applies.');
	await expect(inForce).toContainText(/Maintained\s*At most every 6 hours/);
	await expect(inForce).toContainText(/Old versions kept\s*All: none is cleaned up/);
	await expect(inForce).toContainText(/Index updates\s*Off/);
	const section = await openSetting(page, 'Maintenance policy');
	await expect(section).toContainText('No policy of its own. The policy of project acme applies.');
	await expect(section).not.toContainText('Maintenance off');
});

test('a part of the table that could not be read is said to be, never that the table has none', async ({
	page,
}) => {
	const unread = { status: 503, body: { detail: 'the store is slow' } };
	await seed(page, {
		// The catalog answers `set: false` for a table without a policy. A 404 means that the table has gone since the
		// page was read.
		[`POST /management/v1/table/${TABLE}/policy/describe`]: {
			status: 404,
			body: { detail: 'Table not found' },
		},
		[`POST /v1/table/${TABLE}/tags/list`]: unread,
		[`POST /v1/table/${TABLE}/branches/list`]: unread,
		[`POST /v1/table/${TABLE}/index/list`]: unread,
	});
	await page.goto('/projects/acme/tables/db1%24t');
	await expect(page.getByTestId('health-policy')).toContainText('could not be read right now');
	const policy = await openSetting(page, 'Maintenance policy');
	await expect(policy.getByRole('status')).toContainText('The policy could not be read right now');
	await expect(policy).not.toContainText('No policy');
	await page.keyboard.press('Escape');
	const indexes = await openSetting(page, 'Indexes');
	await expect(indexes).toContainText('The indexes could not be read right now');
	await expect(indexes).not.toContainText('No indexes');

	await page.goto('/projects/acme/tables/db1%24t?tab=versions');
	await expect(page.getByText('The tags could not be read right now.')).toBeVisible();
	await expect(page.getByText('Any other branch could not be read right now.')).toBeVisible();
	await expect(page.getByText(/^No tags|^0 tags|^0 branches/)).toHaveCount(0);
});

test('the schema is a plain read table; column edits live behind the Settings menu', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const schema = page.getByRole('region', { name: 'Schema' });
	await expect(schema.getByRole('table', { name: 'Schema' })).toBeVisible();
	await expect(schema.getByRole('row', { name: /id int64 Not allowed/ })).toBeVisible();
	await expect(schema.getByRole('button')).toHaveCount(0);
	await expect(schema.getByRole('textbox')).toHaveCount(0);
	// By keyboard only.
	await page.getByRole('button', { name: 'Settings' }).focus();
	await page.keyboard.press('Enter');
	await expect(page.getByRole('menuitem')).toHaveText([
		'Columns…',
		'Properties…',
		'Add rows…',
		'Update or delete rows…',
		'Indexes…',
		'Maintenance policy…',
		'Rename, protect or drop…',
	]);
	await expect(page.getByRole('menuitem', { name: 'Columns…' })).toBeFocused();
	await page.keyboard.press('Enter');
	const panel = page.getByRole('dialog', { name: 'Columns' });
	await expect(panel.getByRole('button', { name: 'Rename id' })).toBeVisible();
	await page.keyboard.press('Escape');
	await expect(panel).toBeHidden();
	await expect(page.getByRole('button', { name: 'Settings' })).toBeFocused();
});

test('a person adds a column computed from an SQL expression', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Columns');
	await section.getByLabel('Column name').fill('doubled');
	await section.getByLabel('Value').fill('id * 2');
	await section.getByRole('button', { name: 'Add column' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/add_columns`))
		.toEqual({ new_columns: [{ name: 'doubled', expression: 'id * 2' }] });
});

test('dropping a column waits for its name, typed', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Columns');
	await section.getByRole('button', { name: 'Drop id' }).click();
	const dialog = page.getByRole('alertdialog', { name: 'Drop column id' });
	await expect(dialog.getByRole('button', { name: 'Drop column' })).toBeDisabled();
	await dialog.getByLabel('Type id to confirm').fill('i');
	await expect(dialog.getByRole('button', { name: 'Drop column' })).toBeDisabled();
	expect(await callTo(page, `/v1/table/${TABLE}/drop_columns`)).toBeUndefined();
	await dialog.getByLabel('Type id to confirm').fill('id');
	await dialog.getByRole('button', { name: 'Drop column' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/drop_columns`))
		.toEqual({ columns: ['id'] });
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
});

test('a person renames a column, or leaves it as it was with Escape or Cancel', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Columns');
	// Escape cancels the rename and leaves the panel open.
	await section.getByRole('button', { name: 'Rename id' }).click();
	await section.getByLabel('New name for id').fill('nope');
	await section.getByLabel('New name for id').press('Escape');
	await expect(section.getByLabel('New name for id')).toHaveCount(0);
	await expect(section.getByRole('button', { name: 'Rename id' })).toBeFocused();
	await expect(section).toBeVisible();
	await section.getByRole('button', { name: 'Rename id' }).click();
	await section.getByRole('button', { name: 'Cancel renaming id' }).click();
	expect(await callTo(page, `/v1/table/${TABLE}/alter_columns`)).toBeUndefined();
	await section.getByRole('button', { name: 'Rename id' }).click();
	await section.getByLabel('New name for id').fill('identifier');
	await section.getByRole('button', { name: 'Save the new name of id' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/alter_columns`))
		.toEqual({ alterations: [{ path: 'id', rename: 'identifier' }] });
});

test('a person changes a column’s type', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Columns');
	await section.getByRole('button', { name: 'Change the type of id' }).click();
	await section.getByLabel('New type for id').click();
	await page.getByRole('option', { name: 'float32', exact: true }).click();
	await section.getByRole('button', { name: 'Save the new type of id' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/alter_columns`))
		.toEqual({ alterations: [{ path: 'id', data_type: { type: 'float32' } }] });
});

test('every schema row action is on screen at a phone width', async ({ page }) => {
	// A long location and a long column name.
	await seed(page, {
		[`POST /v1/table/${TABLE}/describe`]: {
			...DESCRIBE,
			location: 's3://acme-bucket/c00ec2df-a95d-4f7b-b6ed-18eb3a20034c',
			schema: {
				fields: [
					{ name: 'id', type: { type: 'int64' }, nullable: false },
					{ name: 'image_mime', type: { type: 'utf8' }, nullable: true },
					{
						name: 'transcription_confidence_score',
						type: { type: 'float32' },
						nullable: true,
					},
				],
			},
		},
	});
	await page.setViewportSize({ width: 390, height: 844 });
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Columns');
	const actions = section.getByRole('row').filter({ hasText: 'image_mime' }).getByRole('button');
	await expect(actions).toHaveCount(4);
	const width = await page.evaluate(() => document.documentElement.clientWidth);
	for (const action of await actions.all()) {
		const box = await action.boundingBox();
		const name = await action.getAttribute('aria-label');
		expect(box, `${name}`).not.toBeNull();
		expect(box!.x, `${name}`).toBeGreaterThanOrEqual(0);
		expect(box!.x + box!.width, `${name}`).toBeLessThanOrEqual(width);
	}
});

test('saving the table’s properties keeps every property shown', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Properties');
	await section.getByRole('button', { name: '+ add row' }).click();
	await section.getByLabel('Property key 2').fill('domain');
	await section.getByLabel('Property value 2').fill('sales');
	await section.getByRole('button', { name: 'Save properties' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/schema_metadata/update`))
		.toEqual({ metadata: { owner: 'data-eng', domain: 'sales' } });
	await expect(section.getByText('Saved.')).toBeVisible();
});

test('a property whose row is removed is deleted from the table', async ({ page }) => {
	// The write merges, so a key that is only left out stays on the table.
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Properties');
	await section.getByRole('button', { name: 'Remove property 1' }).click();
	await section.getByRole('button', { name: 'Save properties' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/schema_metadata/update`))
		.toEqual({ metadata: { owner: null } });
});

test('a person describes a table, and the description shows under its name', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Properties');
	await section.getByLabel('Table description').fill('Page images, one row per scan.');
	await section.getByRole('button', { name: 'Save properties' }).click();
	// One request for all rows, because each request makes a new table version.
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/schema_metadata/update`))
		.toEqual({ metadata: { owner: 'data-eng', description: 'Page images, one row per scan.' } });

	// The page's header shows it. `seed` replaces only the routes it is given.
	await seed(page, {
		[`POST /v1/table/${TABLE}/describe`]: {
			...DESCRIBE,
			metadata: { owner: 'data-eng', description: 'Page images, one row per scan.' },
		},
	});
	await page.reload();
	await expect(page.getByTestId('table-description')).toHaveText('Page images, one row per scan.');
});

test('a table visited again seeds its properties editor from the answer read on this visit', async ({
	page,
}) => {
	// On a return to the page the last answer is shown at once and then read again. A save writes every row, so an editor
	// filled from the old answer would put an old value back.
	const withProperty = (value: string) => ({
		[`POST /v1/table/${TABLE}/describe`]: { ...DESCRIBE, metadata: { k: value } },
	});
	await seed(page, {
		...withProperty('old'),
		...RENAMED_ROUTES,
		'GET /management/v1/tables': { tables: ['db1$t', 'db1$t2'] },
	});
	await page.clock.install();
	await page.goto('/projects/acme/tables/db1%24t');
	const properties = await openSetting(page, 'Properties');
	await expect(properties.getByLabel('Property value 1')).toHaveValue('old');
	await page.keyboard.press('Escape');
	await page
		.getByRole('navigation', { name: 'Breadcrumb' })
		.getByRole('link', { name: 'acme', exact: true })
		.click();
	await page
		.getByRole('navigation', { name: 'Pages' })
		.getByRole('link', { name: 'Warehouses', exact: true })
		.click();
	await page.getByRole('tab', { name: 'tables' }).click();
	await page.getByRole('link', { name: 't2', exact: true }).click();
	await expect(page.getByRole('heading', { name: 'db1 › t2' })).toBeVisible();

	// The property changes while the reader is on another page, and the second read is held back so that the old answer
	// shows first.
	await seed(page, withProperty('new'));
	let release: () => void = () => {};
	const released = new Promise<void>((resolve) => (release = resolve));
	let held: () => void = () => {};
	const asked = new Promise<void>((resolve) => (held = resolve));
	// Playwright matches a glob against the whole URL, query included.
	await page.route(`**/api/catalog/v1/table/${TABLE}/describe?*`, async (route) => {
		held();
		await released;
		await route.continue();
	});
	// An answer younger than one second is used again without a request.
	await page.clock.fastForward(2000);
	await page
		.getByRole('navigation', { name: 'Breadcrumb' })
		.getByRole('link', { name: 'acme', exact: true })
		.click();
	await page
		.getByRole('navigation', { name: 'Pages' })
		.getByRole('link', { name: 'Warehouses', exact: true })
		.click();
	await page.getByRole('tab', { name: 'tables' }).click();
	await page.getByRole('link', { name: 't', exact: true }).click();
	await expect(page.getByRole('heading', { name: 'db1 › t', exact: true })).toBeVisible();
	await asked;
	await openSetting(page, 'Properties');
	await expect(properties.getByLabel('Property value 1')).toHaveCount(0);

	release();
	await expect(properties.getByLabel('Property value 1')).toHaveValue('new');
	await properties.getByRole('button', { name: 'Save properties' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/schema_metadata/update`))
		.toEqual({ metadata: { k: 'new' } });
});

test('a person sets one property of a column, and its others stay', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Properties');
	await section.getByLabel('Column for properties').click();
	await page.getByRole('option', { name: 'id', exact: true }).click();
	await expect(section).toContainText('unit=count');
	await section.getByLabel('Column property key').fill('pii');
	await section.getByLabel('Column property value').fill('false');
	await section.getByRole('button', { name: 'Set', exact: true }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/update_field_metadata`))
		.toEqual({ updates: [{ path: 'id', metadata: { pii: 'false' }, replace: false }] });
});

test('a person deletes one property of a column', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Properties');
	await section.getByLabel('Column for properties').click();
	await page.getByRole('option', { name: 'id', exact: true }).click();
	await section.getByRole('button', { name: 'Delete column property unit' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/update_field_metadata`))
		.toEqual({ updates: [{ path: 'id', metadata: { unit: null }, replace: false }] });
});

test('deleting a tag waits for its name, typed', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	await page.getByRole('button', { name: 'Delete tag blessed' }).click();
	const dialog = page.getByRole('alertdialog', { name: 'Delete tag blessed' });
	await expect(dialog.getByRole('button', { name: 'Delete tag' })).toBeDisabled();
	expect(await callTo(page, `/v1/table/${TABLE}/tags/delete`)).toBeUndefined();
	await dialog.getByLabel('Type blessed to confirm').fill('blessed');
	await dialog.getByRole('button', { name: 'Delete tag' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/tags/delete`))
		.toEqual({ tag: 'blessed' });
});

test('a person moves a tag to another version', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	await page.getByRole('button', { name: 'Move tag blessed' }).click();
	const dialog = page.getByRole('dialog', { name: 'Move tag blessed' });
	await dialog.getByLabel('Version').click();
	await page.getByRole('option', { name: 'v3', exact: true }).click();
	await dialog.getByRole('button', { name: 'Move tag' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/tags/update`))
		.toEqual({ tag: 'blessed', version: 3 });
});

test('a person creates a branch from a version', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	await page.getByRole('button', { name: 'Create branch' }).click();
	const dialog = page.getByRole('dialog', { name: 'Create a branch' });
	await dialog.getByLabel('Branch name').fill('feature');
	await dialog.getByLabel('From version').click();
	await page.getByRole('option', { name: 'v2', exact: true }).click();
	await dialog.getByRole('button', { name: 'Create branch' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/branches/create`))
		.toEqual({ name: 'feature', from_version: 2 });
	await expect(dialog).toBeHidden();
});

test('deleting a branch waits for its name, typed', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	await page.getByRole('button', { name: 'Delete branch dev' }).click();
	const dialog = page.getByRole('alertdialog', { name: 'Delete branch dev' });
	expect(await callTo(page, `/v1/table/${TABLE}/branches/delete`)).toBeUndefined();
	await dialog.getByLabel('Type dev to confirm').fill('dev');
	await dialog.getByRole('button', { name: 'Delete branch' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/branches/delete`))
		.toEqual({ name: 'dev' });
});

test('the schema diff names each column added, removed or changed between two versions', async ({
	page,
}) => {
	const schemas: Record<number, unknown[]> = {
		2: [
			{ name: 'id', type: { type: 'int64' }, nullable: false },
			{ name: 'legacy', type: { type: 'int32' }, nullable: true },
			{ name: 'score', type: { type: 'float' }, nullable: true },
		],
		3: [
			{ name: 'id', type: { type: 'int64' }, nullable: false },
			{ name: 'score', type: { type: 'double' }, nullable: true },
			{ name: 'caption', type: { type: 'utf8' }, nullable: true },
		],
	};
	await page.route(`**/v1/table/${TABLE}/describe*`, async (route) => {
		const body = route.request().postDataJSON() as { version?: number } | null;
		const version = body?.version;
		if (version === undefined) return route.fallback();
		await route.fulfill({
			json: { ...DESCRIBE, version, schema: { fields: schemas[version] ?? [] } },
		});
	});
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	const diff = page.getByRole('table', { name: 'Schema changes from v2 to v3' });
	await expect(diff.getByRole('row', { name: /caption/ })).toContainText('added');
	await expect(diff.getByRole('row', { name: /legacy/ })).toContainText('removed');
	await expect(diff.getByRole('row', { name: /score/ })).toContainText('float, nullable');
	await expect(diff.getByRole('row', { name: /score/ })).toContainText('double, nullable');
	// The heading and three changes: `id` did not change and is left out.
	await expect(diff.getByRole('row')).toHaveCount(4);
	await expect(page.getByText('a renamed column shows as one removed and one added')).toBeVisible();
});

test('a deleted branch the catalog keeps is listed with its deadline, and a person restores it', async ({
	page,
}) => {
	await seed(page, {
		[`POST /management/v1/table/${TABLE}/branches/deleted/list`]: {
			branches: [
				{
					name: 'team/work',
					parent_branch: null,
					parent_version: 2,
					deleted_at: '2026-11-24T12:00:00Z',
					expires_at: '2026-11-25T12:00:00Z',
				},
			],
		},
		[`POST /management/v1/table/${TABLE}/branches/restore`]: { restored: ['team/work'] },
	});
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	const kept = page.getByRole('list', { name: 'Deleted branches' }).getByRole('listitem');
	await expect(kept).toContainText('team/work');
	await expect(kept).toContainText('kept until 2026-11-25 12:00:00 UTC');
	await kept.getByRole('button', { name: 'Restore branch team/work' }).click();
	await expect
		.poll(() => bodyOf(page, `/management/v1/table/${TABLE}/branches/restore`))
		.toEqual({ name: 'team/work' });
});

test('a table shows the version of its Lance file format', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await expect(page.getByTestId('table-stats')).toContainText('Lance, storage version 2.2');
});

/** Puts warehouse `db1` in project `acme` and gives that project its labels. */
async function seedLabels(page: Page): Promise<void> {
	await seed(page, {
		'GET /management/v1/warehouses': {
			warehouses: [
				{
					id: 'db1',
					project: 'acme',
					bucket: 'db1',
					root_uri: 's3://db1',
					status: 'active',
					created_at: '2026-07-01T00:00:00Z',
				},
			],
		},
	});
	await page.request.post(`${MOCK_CATALOG}/__mock/labels`, {
		data: {
			bearer: token,
			warehouses: { db1: 'acme' },
			definitions: [
				{ project: 'acme', name: 'pii', scope: ['table'], kind: 'marker' },
				{
					project: 'acme',
					name: 'sensitivity',
					scope: ['table', 'namespace'],
					kind: 'enumerated',
					allowed_values: ['internal', 'restricted'],
				},
				// Not offered on a table.
				{ project: 'acme', name: 'zone', scope: ['namespace'], kind: 'free_text' },
			],
		},
	});
}

test('a person who may change a table attaches a label its project defines, and removes it', async ({
	page,
}) => {
	await seedLabels(page);
	await page.goto('/projects/acme/tables/db1%24t');
	const labels = page.getByTestId('object-labels');
	await expect(labels).toContainText('This table carries no label.');

	await labels.getByLabel('Label to add').click();
	await expect(page.getByRole('option', { name: 'zone' })).toHaveCount(0);
	await page.getByRole('option', { name: 'pii' }).click();
	await labels.getByRole('button', { name: 'Add label' }).click();
	await expect(labels.getByRole('list', { name: 'Labels on this table' })).toHaveText('pii');

	await labels.getByLabel('Label to add').click();
	await page.getByRole('option', { name: 'sensitivity' }).click();
	await expect(labels.getByRole('button', { name: 'Add label' })).toBeDisabled();
	await labels.getByLabel('Label value').click();
	await page.getByRole('option', { name: 'restricted' }).click();
	await labels.getByRole('button', { name: 'Add label' }).click();
	await expect(labels.getByRole('listitem')).toHaveText(['pii', 'sensitivity=restricted']);

	// By keyboard, because a touch or a key must reach it as well as a pointer.
	await labels.getByRole('button', { name: 'pii', exact: true }).focus();
	await page.keyboard.press('Enter');
	const set = page.getByRole('dialog', { name: 'Label pii' });
	await expect(set).toContainText('Set by e2e');
	await expect(set).toContainText('2026-11-16 08:30:00 UTC');
	await page.keyboard.press('Escape');
	await expect(set).toHaveCount(0);

	await labels.getByRole('button', { name: 'Remove label pii' }).click();
	await expect(labels.getByRole('listitem')).toHaveText(['sensitivity=restricted']);
});

test('a person outside the project who may change its table is offered the project’s labels', async ({
	page,
}) => {
	await seedLabels(page);
	// Somebody who is no member cannot read the project's labels, so the form must take them from the table's own answer.
	await seed(page, {
		'GET /management/v1/projects/acme/labels': {
			status: 404,
			body: { detail: 'project not found: acme' },
		},
		'GET /management/v1/warehouses': { warehouses: [] },
	});
	const definitionReads: string[] = [];
	page.on('request', (req) => {
		if (new URL(req.url()).pathname.endsWith('/projects/acme/labels'))
			definitionReads.push(req.url());
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const labels = page.getByTestId('object-labels');
	await labels.getByLabel('Label to add').click();
	await page.getByRole('option', { name: 'pii' }).click();
	await labels.getByRole('button', { name: 'Add label' }).click();
	await expect(labels.getByRole('listitem')).toHaveText(['pii']);
	expect(definitionReads).toEqual([]);
});

test('a refused label write is said in plain words, and the labels stay as they were', async ({
	page,
}) => {
	await seedLabels(page);
	await seed(page, {
		[`POST /management/v1/table/${TABLE}/labels/set`]: {
			status: 403,
			body: { detail: 'user:e2e lacks can_label on table' },
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const labels = page.getByTestId('object-labels');
	await labels.getByLabel('Label to add').click();
	await page.getByRole('option', { name: 'pii' }).click();
	await labels.getByRole('button', { name: 'Add label' }).click();
	await expect(labels.getByRole('alert')).toHaveText(
		'Denied: attaching a label on this table needs modifier access (can_label).',
	);
	await expect(labels).toContainText('This table carries no label.');
});

test('a table the catalog says lies in no project shows no labels block', async ({ page }) => {
	// Like the catalog, the mock answers 400 to a label request in the estate's own warehouse.
	const id = 'lance_catalog%24provenance%24events';
	await seed(page, {
		[`POST /v1/table/${id}/describe`]: DESCRIBE,
		[`GET /management/v1/table/${id}/tasks`]: { trash: [] },
	});
	const labelsAnswered = page.waitForResponse(
		(res) =>
			res.url().endsWith(`/management/v1/table/${id}/labels/describe`) && res.status() === 400,
	);
	await page.goto(`/projects/acme/tables/${id}`);
	await labelsAnswered;
	await expect(page.getByRole('heading', { name: 'Stats' })).toBeVisible();
	await expect(page.getByTestId('object-labels')).toHaveCount(0);
	await expect(page.getByText('The labels could not be read')).toHaveCount(0);
});

test('a table holding a contract shows its id, version, status, who set it and its columns', async ({
	page,
}) => {
	await seed(page, {
		[`POST /management/v1/table/${TABLE}/contract/describe`]: {
			table: 'db1$t',
			uuid: 'uuid-t',
			set_by: 'dex~owner',
			set_at: '2026-11-16T09:30:00Z',
			contract: {
				apiVersion: 'v3.0.2',
				kind: 'DataContract',
				id: 'orders-contract',
				version: '1.2.0',
				status: 'active',
				schema: [
					{
						name: 't',
						properties: [
							{ name: 'id', physicalType: 'int64', required: true, primaryKey: true },
							{
								name: 'address',
								logicalType: 'object',
								properties: [{ name: 'city', physicalType: 'string' }],
							},
						],
					},
				],
			},
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const contract = page.getByTestId('table-contract');
	await expect(contract).toContainText('orders-contract');
	await expect(contract).toContainText('1.2.0');
	await expect(contract).toContainText('active');
	await expect(contract.locator('[data-slot="subject"]')).toContainText('dex~owner');
	await expect(contract).toContainText('2026-11-16 09:30:00 UTC');
	const rows = contract
		.getByRole('table', { name: 'Columns the contract names' })
		.locator('tbody tr');
	await expect(rows).toHaveCount(3);
	await expect(rows.nth(0)).toHaveText(/id\s*int64\s*yes\s*yes/);
	await expect(rows.nth(1)).toHaveText(/address\s*—\s*no\s*no/);
	await expect(rows.nth(2)).toHaveText(/address\.city\s*string\s*no\s*no/);
});

test('a table holding no contract says so in one line, and names where its owner sets one', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const contract = page.getByTestId('table-contract');
	await expect(contract).toContainText(
		"This table holds no contract. Its owner can set one through the catalog's API (contract/set).",
	);
	await expect(contract.getByRole('table')).toHaveCount(0);
});

test('a refused contract read is said in one line, and the rest of the overview stands', async ({
	page,
}) => {
	await seed(page, {
		[`POST /management/v1/table/${TABLE}/contract/describe`]: {
			status: 403,
			body: { detail: 'user:e2e lacks can_get_metadata on table' },
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	await expect(page.getByTestId('table-contract')).toContainText(
		'The contract could not be read (HTTP 403): user:e2e lacks can_get_metadata on table',
	);
	await expect(page.getByRole('heading', { name: 'Stats' })).toBeVisible();
});

test('a drop waits for the table’s name, typed, closes, and the registry row is gone', async ({
	page,
}) => {
	// Warehouse `db1` keeps a dropped table for an hour.
	await seed(page, {
		'GET /management/v1/warehouses/db1': {
			id: 'db1',
			project: 'acme',
			bucket: 'db1',
			root_uri: 's3://db1',
			status: 'active',
			created_at: '2026-07-01T00:00:00Z',
			delete_profile: { mode: 'soft', grace_days: 1 / 24 },
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	// What the list answers after the drop.
	await seed(page, { 'GET /management/v1/tables': { tables: ['db1$other'] } });
	const danger = await openSetting(page, 'Rename, protect or drop');
	await danger.getByRole('button', { name: 'Drop table' }).click();
	const dialog = page.getByRole('alertdialog', { name: 'Drop table t' });
	await expect(dialog).toContainText('This drops db1$t');
	await expect(dialog).toContainText(
		/recoverable until \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC([+-]\d{2}:\d{2})?/,
	);
	await expect(dialog).not.toContainText('permanently');
	await expect(dialog.getByRole('button', { name: 'Drop table' })).toBeDisabled();
	await dialog.getByLabel('Type t to confirm').fill('t');
	await dialog.getByRole('button', { name: 'Drop table' }).click();
	await expect.poll(() => callTo(page, `/v1/table/${TABLE}/drop`)).toBeDefined();
	// A dialog left open could send the drop a second time.
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	await expect(page).toHaveURL(/\/projects\/acme\/tables$/);
	await expect(page.getByRole('link', { name: 'other', exact: true })).toBeVisible();
	await expect(page.getByRole('link', { name: 't', exact: true })).toHaveCount(0);
});

test('a table dropped from its danger zone leaves the warehouse tree, which listed it', async ({
	page,
}) => {
	const NESTED = 'db1%24ns%24t';
	await seed(page, {
		...Object.fromEntries(
			Object.entries({ ...DETAIL_ROUTES, ...WRITE_ROUTES }).map(([key, value]) => [
				key.replace(TABLE, NESTED),
				value,
			]),
		),
		'GET /v1/namespace/db1/list': { namespaces: ['ns'] },
		'GET /v1/namespace/db1%24ns/table/list': { tables: ['t', 'u'] },
	});
	// Sets what the catalog answers after the drop, while the drop is under way.
	await page.route(`**/api/catalog/v1/table/${NESTED}/drop`, async (route) => {
		await seed(page, { 'GET /v1/namespace/db1%24ns/table/list': { tables: ['u'] } });
		await route.continue();
	});
	await page.goto(`/projects/acme/tables/${NESTED}`);
	const tree = page.getByRole('tree', { name: 'Warehouses of acme' });
	const row = (name: string) => tree.getByRole('treeitem', { name, exact: true });
	await expect(row('t')).toHaveAttribute('aria-current', 'page');
	await expect(row('t')).toHaveAttribute('aria-selected', 'true');
	// Close and open both by hand: levels that opened by themselves would close when the page leaves the table.
	for (const node of ['db1', 'ns']) {
		await row(node).press('ArrowLeft');
		await expect(row(node)).toHaveAttribute('aria-expanded', 'false');
		await row(node).press('ArrowRight');
		await expect(row(node)).toHaveAttribute('aria-expanded', 'true');
	}
	await (
		await openSetting(page, 'Rename, protect or drop')
	)
		.getByRole('button', { name: 'Drop table' })
		.click();
	await page.getByRole('alertdialog').getByLabel('Type t to confirm').fill('t');
	await page.getByRole('alertdialog').getByRole('button', { name: 'Drop table' }).click();
	await expect(page).toHaveURL(/\/projects\/acme\/tables$/);
	await expect(row('u')).toBeVisible();
	await expect(row('t')).toHaveCount(0);
});

test('deregister confirms in its own words, once the table’s name is typed', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await (
		await openSetting(page, 'Rename, protect or drop')
	)
		.getByRole('button', { name: 'Deregister' })
		.click();
	const dialog = page.getByRole('alertdialog', { name: 'Deregister table t' });
	await expect(dialog).toContainText('Its data stays where it is');
	await dialog.getByLabel('Type t to confirm').fill('t');
	await dialog.getByRole('button', { name: 'Deregister', exact: true }).click();
	await expect.poll(() => callTo(page, `/v1/table/${TABLE}/deregister`)).toBeDefined();
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	await expect(page).toHaveURL(/\/projects\/acme\/tables$/);
});

test('cancelling a drop drops nothing', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await (
		await openSetting(page, 'Rename, protect or drop')
	)
		.getByRole('button', { name: 'Drop table' })
		.click();
	await page.getByRole('alertdialog').getByLabel('Type t to confirm').fill('t');
	await page.getByRole('alertdialog').getByRole('button', { name: 'Cancel' }).click();
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	expect(await callTo(page, `/v1/table/${TABLE}/drop`)).toBeUndefined();
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/db1%24t$/);
});

test('a refused drop says so in its dialog and stays on the page', async ({ page }) => {
	await seed(page, {
		[`POST /v1/table/${TABLE}/drop`]: { status: 403, body: { detail: 'forbidden' } },
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const danger = await openSetting(page, 'Rename, protect or drop');
	await danger.getByRole('button', { name: 'Drop table' }).click();
	const dialog = page.getByRole('alertdialog');
	await dialog.getByLabel('Type t to confirm').fill('t');
	await dialog.getByRole('button', { name: 'Drop table' }).click();
	await expect(dialog.getByRole('alert')).toHaveText(
		'You may not drop this table: that is its modifier’s.',
	);
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/db1%24t$/);
});

test('a person renames a table and lands on its page under the new name', async ({ page }) => {
	await seed(page, RENAMED_ROUTES);
	await page.goto('/projects/acme/tables/db1%24t');
	const danger = await openSetting(page, 'Rename, protect or drop');
	await danger.getByLabel('Rename table to').fill('t2');
	await danger.getByRole('button', { name: 'Rename' }).click();
	// No namespace in the body: the table keeps its own.
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/rename`))
		.toEqual({ new_table_name: 't2' });
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/db1%24t2$/);
	await expect(page.getByRole('heading', { name: 'db1 › t2' })).toBeVisible();
});

test('a rename to a name already taken says so and stays on the page', async ({ page }) => {
	// The catalog answers 409 when the new name is taken.
	await seed(page, {
		[`POST /v1/table/${TABLE}/rename`]: { status: 409, body: { detail: 'conflict' } },
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const danger = await openSetting(page, 'Rename, protect or drop');
	await danger.getByLabel('Rename table to').fill('other');
	await danger.getByRole('button', { name: 'Rename' }).click();
	await expect(danger.getByRole('alert')).toHaveText('A table named db1$other already exists.');
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/db1%24t$/);
	await expect(page.getByRole('heading', { name: 'db1 › t' })).toBeVisible();
});

test('the protection toggle sits beside the drop, reads the flag and sets it', async ({ page }) => {
	await seed(page, {
		[`GET /management/v1/table/${TABLE}/protection`]: {
			id: 'db1$t',
			protected: false,
			set_by: null,
		},
		[`POST /management/v1/table/${TABLE}/protection`]: {
			id: 'db1$t',
			protected: true,
			set_by: 'e2e',
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const danger = await openSetting(page, 'Rename, protect or drop');
	const toggle = danger.getByRole('switch', { name: 'Protected from a drop' });
	await expect(toggle).not.toBeChecked();
	await expect(danger.getByRole('button', { name: 'Drop table' })).toBeVisible();
	await toggle.click();
	await expect
		.poll(async () =>
			(await calls(page))
				.filter((c) => c.path === `/management/v1/table/${TABLE}/protection`)
				.map((c) => c.body)
				.find(Boolean),
		)
		.toEqual({ protected: true });
	await expect(toggle).toBeChecked();
});

const protectionPosts = async (page: Page): Promise<unknown[]> =>
	(await calls(page))
		.filter((c) => c.path === `/management/v1/table/${TABLE}/protection` && c.body)
		.map((c) => c.body);

test('clearing the protection waits for the table’s name, typed; one press sends nothing', async ({
	page,
}) => {
	await seed(page, {
		[`GET /management/v1/table/${TABLE}/protection`]: {
			id: 'db1$t',
			protected: true,
			set_by: 'e2e',
		},
		[`POST /management/v1/table/${TABLE}/protection`]: {
			id: 'db1$t',
			protected: false,
			set_by: null,
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const danger = await openSetting(page, 'Rename, protect or drop');
	const toggle = danger.getByRole('switch', { name: 'Protected from a drop' });
	await expect(toggle).toBeChecked();
	await toggle.click();
	const confirm = page.getByRole('alertdialog');
	await expect(confirm.getByRole('button', { name: 'Clear protection' })).toBeDisabled();
	expect(await protectionPosts(page)).toEqual([]);
	await confirm.getByLabel(/Type .* to confirm/).fill('t');
	await confirm.getByRole('button', { name: 'Clear protection' }).click();
	await expect.poll(() => protectionPosts(page)).toEqual([{ protected: false }]);
	await expect(confirm).toBeHidden();
	await expect(toggle).not.toBeChecked();
});

test('a refused clear of the protection says so in its dialog, and the switch stays on', async ({
	page,
}) => {
	await seed(page, {
		[`GET /management/v1/table/${TABLE}/protection`]: {
			id: 'db1$t',
			protected: true,
			set_by: 'e2e',
		},
		[`POST /management/v1/table/${TABLE}/protection`]: { status: 403, body: { detail: 'no' } },
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const danger = await openSetting(page, 'Rename, protect or drop');
	const toggle = danger.getByRole('switch', { name: 'Protected from a drop' });
	await toggle.click();
	const confirm = page.getByRole('alertdialog');
	await confirm.getByLabel(/Type .* to confirm/).fill('t');
	await confirm.getByRole('button', { name: 'Clear protection' }).click();
	await expect(confirm.getByRole('alert')).toContainText(
		'You may not change this table’s protection',
	);
	await expect.poll(() => protectionPosts(page)).toEqual([{ protected: false }]);
	await page.keyboard.press('Escape');
	await expect(toggle).toBeChecked();
});

test('a refused protection write leaves the switch at the table’s own state', async ({ page }) => {
	await seed(page, {
		[`POST /management/v1/table/${TABLE}/protection`]: { status: 403, body: { detail: 'no' } },
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const danger = await openSetting(page, 'Rename, protect or drop');
	const toggle = danger.getByRole('switch', { name: 'Protected from a drop' });
	await toggle.click();
	await expect(danger.getByRole('alert')).toContainText(
		'You may not change this table’s protection',
	);
	await expect(toggle).not.toBeChecked();
});

test('a person updates the rows a filter matches, and reads how many changed', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Update or delete rows');
	await section.getByLabel('Row filter').fill('id > 3');
	await section.getByLabel('Column 1', { exact: true }).fill('name');
	await section.getByLabel('New value 1').fill("'x'");
	await section.getByRole('button', { name: 'Update rows' }).click();
	// Each update is a pair of column and SQL expression.
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/update`))
		.toEqual({ predicate: 'id > 3', updates: [['name', "'x'"]] });
	await expect(section).toContainText('Updated 2 rows → v4.');
});

test('a half-filled column and new value blocks the update with an inline hint', async ({
	page,
}) => {
	// If a half-filled pair were left out, the write would differ from the form on screen.
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Update or delete rows');
	const update = section.getByRole('button', { name: 'Update rows' });
	await section.getByLabel('Column 1', { exact: true }).fill('name');
	await expect(update).toBeDisabled();
	await expect(section).toContainText('A column is missing its new value');
	await section.getByLabel('New value 1').fill("'x'");
	await expect(update).toBeEnabled();
	await expect(section.getByText('A column is missing its new value')).toHaveCount(0);
	expect(await callTo(page, `/v1/table/${TABLE}/update`)).toBeUndefined();
	// A second pair, half filled.
	await section.getByRole('button', { name: '+ add a column' }).click();
	await section.getByLabel('New value 2').fill('true');
	await expect(update).toBeDisabled();
	await expect(section).toContainText('A column is missing its new value');
});

test('an update without a filter, which changes every row, waits for the table’s name', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Update or delete rows');
	await section.getByLabel('Column 1', { exact: true }).fill('flag');
	await section.getByLabel('New value 1').fill('true');
	await section.getByRole('button', { name: 'Update rows' }).click();
	// Without a condition every row changes, so the table's name must be typed first.
	expect(await callTo(page, `/v1/table/${TABLE}/update`)).toBeUndefined();
	const confirm = page.getByRole('alertdialog');
	await confirm.getByLabel(/Type .* to confirm/).fill('t');
	await confirm.getByRole('button', { name: 'Update every row' }).click();
	// The predicate is left out; an empty string would mean something else.
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/update`))
		.toEqual({ updates: [['flag', 'true']] });
});

test('deleting rows waits for the table’s name, typed', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Update or delete rows');
	await section.getByLabel('Row filter').fill('id = 9');
	await section.getByRole('button', { name: 'Delete rows' }).click();
	// Opening the dialog sends nothing.
	expect(await callTo(page, `/v1/table/${TABLE}/delete`)).toBeUndefined();
	const confirm = page.getByRole('alertdialog');
	await expect(confirm.getByRole('button', { name: 'Delete rows' })).toBeDisabled();
	await confirm.getByLabel(/Type .* to confirm/).fill('t');
	await confirm.getByRole('button', { name: 'Delete rows' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/delete`))
		.toEqual({ predicate: 'id = 9' });
	// The answer to a delete has no row count.
	await expect(section).toContainText('Deleted rows matching the predicate → v5.');
	// A second delete asks for the name again.
	await expect(confirm).toHaveCount(0);
	await section.getByRole('button', { name: 'Delete rows' }).click();
	await expect(confirm.getByLabel(/Type .* to confirm/)).toHaveValue('');
	await expect(confirm.getByRole('button', { name: 'Delete rows' })).toBeDisabled();
});

test('a reader who may not change rows is told what access that needs', async ({ page }) => {
	await seed(page, {
		[`POST /v1/table/${TABLE}/update`]: { status: 403, body: { detail: 'forbidden' } },
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Update or delete rows');
	await section.getByLabel('Row filter').fill('id > 3');
	await section.getByLabel('Column 1', { exact: true }).fill('name');
	await section.getByLabel('New value 1').fill("'x'");
	await section.getByRole('button', { name: 'Update rows' }).click();
	await expect(section).toContainText(
		'You may not change this table’s rows: that needs write access to it.',
	);
});

test('a column’s backfill is shown but cannot be used, and says what to use instead', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Columns');
	const backfill = section.getByRole('button', { name: 'Backfill id' });

	await expect(backfill).toBeVisible();
	// `aria-disabled`, because a `disabled` button gets no focus and its reason could not be read.
	await expect(backfill).toHaveAttribute('aria-disabled', 'true');
	await expect(backfill).toHaveAccessibleDescription(
		/“Update or delete rows” in the table’s Settings does the same job/,
	);
});

test('a declared table says so, reads no data door, and offers only its first write', async ({
	page,
}) => {
	await seed(page, {
		'POST /v1/table/db1%24fresh/describe': {
			location: 's3://lance-catalog/db1$fresh',
			is_only_declared: true,
		},
		'POST /v1/table/db1%24fresh/create': { version: 1 },
	});
	const created: string[] = [];
	await page.route('**/api/catalog/v1/table/db1%24fresh/create', async (route) => {
		created.push(route.request().method());
		await route.fulfill({ status: 200, contentType: 'application/json', body: '{"version":1}' });
	});
	// Collected in the browser, because the mock records only the requests it can answer.
	const sent: string[] = [];
	page.on('request', (req) => {
		const path = new URL(req.url()).pathname;
		if (path.startsWith('/api/catalog/') && path.includes('db1%24fresh'))
			sent.push(path.replace('/api/catalog', ''));
	});
	await page.goto('/projects/acme/tables/db1%24fresh');
	const state = page.getByTestId('declared-table');
	await expect(state).toContainText('Declared, waiting for its first write');
	await expect(page.getByRole('tab')).toHaveCount(0);
	await expect(page.getByText('Catalog unreachable')).toHaveCount(0);
	await expect(page.getByRole('button', { name: 'Add column' })).toHaveCount(0);
	expect(sent).toEqual(['/v1/table/db1%24fresh/describe']);
	await state.getByLabel('First rows, as a JSON array of objects').fill('[{"id": 1}]');
	await state.getByRole('button', { name: 'Write first rows' }).click();
	await expect.poll(() => created).toEqual(['POST']);
});

const GONE = 'db1%24dropped';
const TRASH_ENTRY = {
	kind: 'table',
	id: 'db1$dropped',
	uuid: '7c1d2e3f-0000-4000-8000-000000000075',
	location: 's3://lance-catalog/db1$dropped',
	dropped_by: 'dex~08a8684b-db88-4b73-90a9-3cd1661f5431',
	dropped_at: '2026-08-01T09:15:00Z',
	expires_at: '2026-08-08T09:15:00Z',
};

/** An earlier table of the same name, dropped too. */
const EARLIER_ENTRY = {
	...TRASH_ENTRY,
	uuid: '7c1d2e3f-0000-4000-8000-000000000074',
	dropped_at: '2026-07-30T09:15:00Z',
	expires_at: '2026-08-06T09:15:00Z',
};

const notRegistered: Record<string, unknown> = {
	[`POST /v1/table/${GONE}/describe`]: { status: 404, body: { detail: 'Table not found' } },
};

/** A dropped table that can still be restored. */
const droppedRoutes = (): Record<string, unknown> => ({
	...notRegistered,
	[`GET /management/v1/table/${GONE}/tasks`]: { trash: [EARLIER_ENTRY, TRASH_ENTRY] },
});

test('a dropped-but-recoverable table offers undrop, with the real deadline', async ({ page }) => {
	await seed(page, droppedRoutes());
	await page.goto(`/projects/acme/tables/${GONE}`);

	const panel = page.getByRole('region', { name: /still recoverable/ });
	await expect(panel).toBeVisible();
	await expect(panel).toContainText('still recoverable');
	await expect(panel).toContainText('s3://lance-catalog/db1$dropped');
	await expect(panel).toContainText('recoverable until 2026-08-08 09:15:00 UTC');
	// The catalog knows no name for this principal, so its key is shown.
	await expect(panel).toContainText(TRASH_ENTRY.dropped_by);
	await expect(panel.getByRole('button', { name: `Copy ${TRASH_ENTRY.dropped_by}` })).toBeVisible();
	await expect(panel.getByRole('button', { name: 'Undrop this table' })).toBeVisible();

	// The catalog refuses an undrop past the deadline.
	await seed(page, {
		[`GET /management/v1/table/${GONE}/tasks`]: { trash: [{ ...TRASH_ENTRY, expired: true }] },
	});
	await page.reload();
	await expect(page.getByRole('region', { name: /can no longer be recovered/ })).toContainText(
		'was recoverable until 2026-08-08 09:15:00 UTC',
	);
	await expect(page.getByRole('button', { name: 'Undrop this table' })).toHaveCount(0);
});

test('a trash record the console cannot read is said to be unreadable, not that the data is gone', async ({
	page,
}) => {
	// Only a 404 means that nothing can be restored. After any other failure the table may still be in the trash.
	await seed(page, {
		...notRegistered,
		[`GET /management/v1/table/${GONE}/tasks`]: {
			status: 500,
			body: { detail: 'trash store unreachable' },
		},
	});
	await page.goto(`/projects/acme/tables/${GONE}`);

	const panel = page.getByRole('status').filter({ hasText: 'Could not read this table' });
	await expect(panel).toBeVisible();
	await expect(panel).toContainText('Could not read this table');
	await expect(panel).toContainText('trash store unreachable');
	await expect(page.getByTestId('table-not-visible')).toHaveCount(0);
});

test('a person undrops a table, and it opens again', async ({ page }) => {
	await seed(page, {
		...droppedRoutes(),
		[`POST /management/v1/table/${GONE}/undrop`]: { location: TRASH_ENTRY.location },
	});
	await page.goto(`/projects/acme/tables/${GONE}`);
	await expect(page.getByRole('region', { name: /still recoverable/ })).toBeVisible();

	// The newest drop of the name.
	const undrop = `/management/v1/table/${GONE}/undrop?uuid=${TRASH_ENTRY.uuid}`;
	expect(await callTo(page, undrop)).toBeUndefined();
	await seed(page, {
		[`POST /v1/table/${GONE}/describe`]: { ...DESCRIBE, location: TRASH_ENTRY.location },
	});
	await page.getByRole('button', { name: 'Undrop this table' }).click();
	await expect(page.getByRole('heading', { name: 'Schema' })).toBeVisible();
	await expect(page.getByRole('region', { name: /still recoverable/ })).toHaveCount(0);
	await expect.poll(async () => await callTo(page, undrop)).not.toBeUndefined();
});

test('a refused undrop shows the catalog’s reason, and can be tried again', async ({ page }) => {
	await seed(page, {
		...droppedRoutes(),
		[`POST /management/v1/table/${GONE}/undrop`]: {
			status: 403,
			body: { detail: 'can_delete required on table:db1$dropped' },
		},
	});
	await page.goto(`/projects/acme/tables/${GONE}`);
	await page.getByRole('button', { name: 'Undrop this table' }).click();

	await expect(page.getByTestId('undrop-problem')).toContainText('can_delete required');
	// The panel stays, so that the reader can try again.
	await expect(page.getByRole('region', { name: /still recoverable/ })).toBeVisible();
});

test('a missing table reads as one the reader may not see, and is offered no recovery', async ({
	page,
}) => {
	// Nothing is in the trash, so the mock answers 404, as the catalog does.
	await seed(page, notRegistered);
	await page.goto(`/projects/acme/tables/${GONE}`);

	// The catalog answers the same 404 for a table the reader may not see.
	await expect(page.getByTestId('table-not-visible')).toHaveText(
		`No table ${decodeURIComponent(GONE)} that you can see: it does not exist, or you hold no grant on it.`,
	);
	await expect(page.getByRole('region', { name: /still recoverable/ })).toHaveCount(0);
	await expect(page.getByText('Could not read this table')).toHaveCount(0);
});

test('Connect copies the reader’s own token, says what it carries and when it ends, and shows it nowhere', async ({
	context,
	page,
}) => {
	await context.grantPermissions(['clipboard-read', 'clipboard-write']);
	await page.goto('/projects/acme/tables/db1%24t?tab=connect');
	const connect = page.getByTestId('connect');
	await expect(connect.getByTestId('token-terms')).toHaveText(
		/It carries all your rights in rask and works until \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC/,
	);
	await connect.getByRole('button', { name: 'Copy token' }).click();
	await expect(connect.getByRole('status')).toContainText('Token copied.');
	expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(token);
	const kept = await page.evaluate(() =>
		[
			document.documentElement.outerHTML,
			...[localStorage, sessionStorage].map((s) => JSON.stringify(s)),
		].join(),
	);
	expect(kept).not.toContain(token);

	await page.evaluate(() => {
		navigator.clipboard.writeText = () => Promise.reject(new Error('refused'));
	});
	await connect.getByRole('button', { name: 'Copy token' }).click();
	await expect(connect.getByRole('alert')).toContainText('The browser refused the copy');
});
