import { expect, test, type Locator, type Page, type Route } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';

// Hermetic /tables/<id> coverage (#64/#66/#65/#73/#74/#75/#76/#85). Guards the version-management
// surface the wrong-image deploy proved was unguarded: the manifest-per-commit version table, the
// branches row, the tag-a-version form, and the two-click restore control — plus the maintenance,
// schema-evolution, index, row-op and danger-zone writes.
//
// The detail aggregate and every write are seeded on, and asserted through, the mock catalog's
// per-bearer ledger, so the assertions name the operation's own path (`add_columns`,
// `drop_columns`, `tags/create`).
//
// One thing stays at the browser boundary and stays on `page.route`: the Arrow-IPC row insert (a
// keep-bytes route by verdict).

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
		fields: [{ name: 'id', type: 'int64', nullable: false, metadata: { unit: 'count' } }],
	},
	// #74 tail — table-level schema metadata (properties editor seed), beside the file format the catalog answers under
	// its reserved keys ([[LH-260]]), which no save may send back.
	metadata: {
		owner: 'data-eng',
		'rask.data_storage_version': '2.2',
		'rask.stable_row_ids': 'true',
	},
};

/** The six POST-shaped catalog reads the detail aggregate fans out to, seeded part by part — the
 *  page is gated on `describe`, the rest are per-part optional. */
const DETAIL_ROUTES: Record<string, unknown> = {
	[`POST /v1/table/${TABLE}/describe`]: DESCRIBE,
	[`POST /v1/table/${TABLE}/stats`]: { num_rows: 100, total_bytes: 2048, num_indices: 1 },
	[`POST /v1/table/${TABLE}/tags/list`]: { tags: { blessed: { version: 2 } } },
	[`POST /v1/table/${TABLE}/branches/list`]: {
		branches: {
			main: { createAt: 1_700_000_000, manifestSize: 512 },
			dev: { createAt: 1_700_000_100, manifestSize: 1024 },
		},
	},
	[`POST /v1/table/${TABLE}/index/list`]: {
		indexes: [{ index_name: 'id_idx', columns: ['id'], index_type: 'BTREE' }],
	},
	// A live table's maintenance view: no pass has run, nothing is due, and it is not protected.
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
	},
};

/** #113 the commit log the History tab reads (a GET on the keep-bytes `[id]/[...rest]` proxy). The
 *  tip agrees with `describe.version`, so the restore control's staleness pre-flight passes. */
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

/** Every write the page can make, answered exactly as the catalog would. */
const WRITE_ROUTES: Record<string, unknown> = {
	[`POST /v1/table/${TABLE}/tags/create`]: { version: 3 },
	[`POST /v1/table/${TABLE}/tags/delete`]: { version: 5 },
	[`POST /v1/table/${TABLE}/tags/update`]: { version: 5 },
	[`POST /v1/table/${TABLE}/branches/create`]: { version: 5 },
	[`POST /v1/table/${TABLE}/branches/delete`]: { version: 5 },
	[`POST /v1/table/${TABLE}/restore`]: { version: 4 },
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

/** The renamed table's detail, for the rename-navigates test. */
const RENAMED_ROUTES: Record<string, unknown> = {
	'POST /v1/table/db1%24t2/describe': { ...DESCRIBE, location: 's3://lance-catalog/db1$t2' },
	'POST /v1/table/db1%24t2/stats': { num_rows: 100, total_bytes: 2048, num_indices: 1 },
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

/** The FIRST call to `path`, or undefined — the ledger's answer to "did this write fire, and with
 *  what body?". `undefined` is the assertion for "it must not have fired yet". */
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
		'GET /v1/table': { tables: ['db1$t', 'db1$other'] },
		[`GET /management/v1/table/${TABLE}/history`]: HISTORY,
	});
});

/** #113 the version/branch/tag surface lives on the History tab now, not in an overview section. */
/** Opens one of the table's settings from its Settings menu (#901): every write lives behind it, in a side
 *  panel named by the item. */
async function openSetting(page: Page, item: string): Promise<Locator> {
	await page.getByRole('button', { name: 'Settings' }).click();
	await page.getByRole('menuitem', { name: `${item}…` }).click();
	return page.getByRole('dialog', { name: item });
}

async function openHistory(page: Page): Promise<void> {
	await page.getByRole('tab', { name: 'versions' }).click();
	await expect(page.getByRole('region', { name: 'Commit log' })).toBeVisible();
}

test('the commit log lists every version newest-first, with branches and tags (#66/#113)', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await expect(page.getByRole('heading', { name: 'db1 › t' })).toBeVisible();
	// A tab names its panel only when that panel is on the page: no aria-controls points at nothing.
	for (const tab of await page.getByRole('tab').all()) {
		const panel = await tab.getAttribute('aria-controls');
		if (panel !== null) await expect(page.locator(`[id="${panel}"]`)).toHaveCount(1);
	}
	// The old surface is GONE from overview — one version table in the app, not two.
	await expect(page.getByText('Versions, branches & tags')).toHaveCount(0);
	await openHistory(page);
	const section = page.getByRole('region', { name: 'Commit log' });
	const log = section.getByTestId('commit-log');
	await expect(log.getByRole('row').nth(1)).toContainText('v3');
	await expect(log).toContainText('v1');
	// the tag decorates the version it pins, on that row — not in a disconnected chip row far below
	await expect(log.getByRole('row', { name: /v2/ }).first()).toContainText('blessed');
	// branches + tags sections moved with it
	await expect(section.getByRole('list', { name: 'Branches' })).toContainText('main');
	await expect(section.getByRole('list', { name: 'Tags' })).toContainText(/blessed\s*names v2/);
	// the version tab shows no open create form: each create is an action that opens one (#901)
	await expect(section.getByRole('textbox', { name: /name/i })).toHaveCount(0);
	await expect(section.getByRole('button', { name: 'Create branch' })).toBeVisible();
	await expect(section.getByRole('button', { name: 'Create tag' })).toBeVisible();
});

test('tagging is a per-row action on the selected commit (#64/#113)', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	// "pin THIS version" — select the commit, then name it. No version dropdown to get wrong.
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

test('restore needs the version TYPED before it posts {version} (#64/#113)', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	await page.getByRole('button', { name: 'Details of v2', exact: true }).click();
	await page.getByTestId('commit-panel').getByRole('button', { name: 'Restore v2' }).click();
	// The dialog says what a restore actually does — it mints a NEW version, it does not rewrite history.
	const dialog = page.getByRole('alertdialog', { name: 'Restore version 2' });
	await expect(dialog).toContainText('A new version is written');
	// Opening is not confirming, and the confirm stays disabled until the identifier matches.
	expect(await callTo(page, `/v1/table/${TABLE}/restore`)).toBeUndefined();
	await expect(dialog.getByRole('button', { name: 'Restore' })).toBeDisabled();
	await dialog.getByLabel('Type v2 to confirm').fill('v9');
	await expect(dialog.getByRole('button', { name: 'Restore' })).toBeDisabled();
	await dialog.getByLabel('Type v2 to confirm').fill('v2');
	await dialog.getByRole('button', { name: 'Restore' }).click();
	await expect.poll(() => bodyOf(page, `/v1/table/${TABLE}/restore`)).toEqual({ version: 2 });
});

test('an insert the catalog answers too late is not confirmed, and its retry sends the same key (#64, LH-577)', async ({
	page,
}) => {
	// The insert keeps its bytes route (Arrow IPC in), so it is a BROWSER call that page.route sees. The stand-in
	// catalog commits each request on arrival and answers a key it has seen with that key's first answer, as the
	// catalog's insert door does; the first answer is held past the console's write timeout, which the page's clock
	// runs out without the test waiting for it.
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

	// Past a poll's timeout the write is still waited for; past the write's own it is not confirmed.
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

test('the catalog builds and compacts nothing: no index-build or compact control (#587)', async ({
	page,
}) => {
	// Index builds and compaction are bring-your-own compute: the catalog's create_index /
	// create_scalar_index answer 406 and it has no compact door, so the page offers neither.
	await page.goto('/projects/acme/tables/db1%24t');
	const indexes = await openSetting(page, 'Indexes');
	await expect(indexes.getByRole('button', { name: 'drop index id_idx' })).toBeVisible();
	await expect(indexes.getByRole('button', { name: 'Build index' })).toHaveCount(0);
	await expect(indexes.getByLabel('Index column')).toHaveCount(0);
	await page.keyboard.press('Escape');
	const maintenance = await openSetting(page, 'Maintenance policy');
	await expect(maintenance.getByRole('button', { name: 'Preview' })).toBeVisible();
	await expect(maintenance.getByRole('button', { name: 'Compact now' })).toHaveCount(0);
});

test('drops an index once its name is typed (#73)', async ({ page }) => {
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

test('GC preview lists reclaimable versions + protected tags (#75)', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Maintenance policy');
	const gc = section.getByRole('group', { name: 'Garbage collection' });
	await gc.getByRole('spinbutton', { name: 'keep last' }).fill('2');
	await gc.getByRole('button', { name: 'Preview' }).click();
	await expect(gc).toContainText('1 version reclaimable');
	await expect(gc).toContainText('blessed→v2'); // tag protection surfaced
	expect(await bodyOf(page, `/management/v1/table/${TABLE}/maintenance/preview`)).toEqual({
		retention_days: null,
		retain_versions: 2,
	});
});

test('GC reclaim waits for the table name, typed, and posts to /maintenance/run (#75)', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const gc = (await openSetting(page, 'Maintenance policy')).getByRole('group', {
		name: 'Garbage collection',
	});
	await gc.getByRole('spinbutton', { name: 'keep last' }).fill('2');
	await gc.getByRole('button', { name: 'Preview' }).click();
	await gc.getByRole('button', { name: 'Reclaim now' }).click();
	// opening the confirmation runs nothing; its action is armed only by the table's name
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

test('a bound changed after its preview offers no reclaim until it is previewed again (#901)', async ({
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
	// the count the confirm would state belongs to the old bound: neither it nor its action stays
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

test('a preview answered after its bound was edited is not shown (#901)', async ({ page }) => {
	let release = (): void => {};
	const held = new Promise<void>((resolve) => (release = resolve));
	await page.route(/\/maintenance\/preview$/, async (route) => {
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
	await expect
		.poll(() => callTo(page, `/management/v1/table/${TABLE}/maintenance/preview`))
		.toBeUndefined();
	await keep.fill('1');
	release();
	await expect
		.poll(() => callTo(page, `/management/v1/table/${TABLE}/maintenance/preview`))
		.toBeDefined();
	await expect(gc.getByRole('button', { name: 'Preview' })).toBeEnabled();
	await expect(gc).not.toContainText('reclaimable');
	await expect(gc.getByRole('button', { name: 'Reclaim now' })).toHaveCount(0);
});

test('a table’s maintenance view reads its last pass, what is due and the policy in force (#901)', async ({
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
	// The overview offers no write: the policy is changed from the Settings menu.
	await expect(health.getByRole('button')).toHaveCount(0);
	const settings = await openSetting(page, 'Maintenance policy');
	await expect(settings.getByRole('button', { name: 'Edit' })).toBeVisible();
});

test('a table holding no policy says the global defaults apply', async ({ page }) => {
	await seed(page, {
		[`POST /management/v1/table/${TABLE}/policy/describe`]: {
			kind: 'table',
			id: 'db1$t',
			set: false,
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	await expect(page.getByTestId('health-policy')).toContainText(
		'No policy of its own: its namespace’s policy applies, or else the estate’s defaults.',
	);
	const section = await openSetting(page, 'Maintenance policy');
	await expect(section).toContainText('No policy of its own');
	await expect(section).not.toContainText('Maintenance off');
});

test('a policy read that answers not found says the policy is unavailable, never that none is set', async ({
	page,
}) => {
	// The catalog answers a table holding no policy `set: false`, so a 404 here is the table gone since the
	// page's own describe: "no policy" would invite a write against a stale read.
	await seed(page, {
		[`POST /management/v1/table/${TABLE}/policy/describe`]: {
			status: 404,
			body: { detail: 'Table not found' },
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	await expect(page.getByTestId('health-policy')).toContainText('could not be read right now');
	const section = await openSetting(page, 'Maintenance policy');
	await expect(section.getByRole('status')).toContainText('The policy could not be read right now');
	await expect(section).not.toContainText('No policy');
});

test('the schema is a plain read table; column edits live behind the Settings menu (#901)', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const schema = page.getByRole('region', { name: 'Schema' });
	await expect(schema.getByRole('table', { name: 'Schema' })).toBeVisible();
	await expect(schema.getByRole('row', { name: /id int64 Not allowed/ })).toBeVisible();
	await expect(schema.getByRole('button')).toHaveCount(0);
	await expect(schema.getByRole('textbox')).toHaveCount(0);
	// The Settings menu holds every write, the destructive group last, and is driven from the keyboard alone.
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

test('add-column posts a SQL-expression column (#74)', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Columns');
	await section.getByLabel('Column name').fill('doubled');
	await section.getByLabel('Value').fill('id * 2');
	await section.getByRole('button', { name: 'Add column' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/add_columns`))
		.toEqual({ new_columns: [{ name: 'doubled', expression: 'id * 2' }] });
});

test('dropping a column waits for its name, typed, then posts {columns} (#74, #901)', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Columns');
	await section.getByRole('button', { name: 'Drop id' }).click();
	// The button only asks: nothing is dropped until the column's name is typed and the dialog's own button says so.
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

test('rename-column posts an alter path→rename, and Escape or the named cancel leaves it (#74, #901)', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Columns');
	// Escape from the field cancels with nothing written, keeps the panel open, and gives focus back.
	await section.getByRole('button', { name: 'Rename id' }).click();
	await section.getByLabel('New name for id').fill('nope');
	await section.getByLabel('New name for id').press('Escape');
	await expect(section.getByLabel('New name for id')).toHaveCount(0);
	await expect(section.getByRole('button', { name: 'Rename id' })).toBeFocused();
	await expect(section).toBeVisible();
	// The cancel control is named, not "×".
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

test('re-type-column posts an alter path→data_type (#74 tail)', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Columns');
	await section.getByRole('button', { name: 'Change the type of id' }).click();
	// the target type is the design system's Select (bits-ui) — open it, pick float32
	await section.getByLabel('New type for id').click();
	await page.getByRole('option', { name: 'float32', exact: true }).click();
	await section.getByRole('button', { name: 'Save the new type of id' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/alter_columns`))
		.toEqual({ alterations: [{ path: 'id', data_type: { type: 'float32' } }] });
});

test('every schema row action is on screen at a phone width', async ({ page }) => {
	// A table as one is written: a location under a uuid, and a column with a long name.
	await seed(page, {
		[`POST /v1/table/${TABLE}/describe`]: {
			...DESCRIBE,
			location: 's3://acme-bucket/c00ec2df-a95d-4f7b-b6ed-18eb3a20034c',
			schema: {
				fields: [
					{ name: 'id', type: 'int64', nullable: false },
					{ name: 'image_mime', type: 'utf8', nullable: true },
					{ name: 'transcription_confidence_score', type: 'float32', nullable: true },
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

test('save table properties posts every live key (#74 tail)', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Properties');
	// the seed row is describe.metadata { owner: "data-eng" }; add a second key, then save
	await section.getByRole('button', { name: '+ add row' }).click();
	await section.getByLabel('Property key 2').fill('domain');
	await section.getByLabel('Property value 2').fill('sales');
	await section.getByRole('button', { name: 'Save properties' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/schema_metadata/update`))
		.toEqual({ metadata: { owner: 'data-eng', domain: 'sales' } });
	await expect(section.getByText('Saved.')).toBeVisible();
});

test('removing a property row posts a null-valued key (#78)', async ({ page }) => {
	// The × used to just drop the row from the local map — and since the write MERGES, the key stayed on
	// the table while the UI said "Saved." Removal has to be SAID, not implied by omission.
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Properties');
	await section.getByRole('button', { name: 'Remove property 1' }).click();
	await section.getByRole('button', { name: 'Save properties' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/schema_metadata/update`))
		.toEqual({ metadata: { owner: null } });
});

test('the description is a first-class field and renders under the table name (#78)', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Properties');
	await section.getByLabel('Table description').fill('Page images, one row per scan.');
	await section.getByRole('button', { name: 'Save properties' }).click();
	// ONE post carries the description alongside the untouched rows — a separate call would be a second
	// Lance version for a single edit.
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/schema_metadata/update`))
		.toEqual({ metadata: { owner: 'data-eng', description: 'Page images, one row per scan.' } });

	// and the detail header reads it back (read-only there — the editor is the one door). `seed` merges
	// per key, so overriding `describe` alone leaves the rest of the fixture standing.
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
	// The read layer keeps a table's last answer for the session and paints it at once on a return, then
	// re-reads. The editor seeds once, and a save upserts every row, so an editor seeded from the kept
	// answer would write a property's earlier value back over the one the catalog holds now.
	const withProperty = (value: string) => ({
		[`POST /v1/table/${TABLE}/describe`]: { ...DESCRIBE, metadata: { k: value } },
	});
	await seed(page, {
		...withProperty('old'),
		...RENAMED_ROUTES,
		'GET /v1/table': { tables: ['db1$t', 'db1$t2'] },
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
	await page.getByRole('tab', { name: 'tables' }).click();
	await page.getByRole('link', { name: 't2', exact: true }).click();
	await expect(page.getByRole('heading', { name: 'db1 › t2' })).toBeVisible();

	// The catalog's answer changes while the reader is elsewhere, and the return's re-read is held so the
	// kept answer is on screen first.
	await seed(page, withProperty('new'));
	let release: () => void = () => {};
	const released = new Promise<void>((resolve) => (release = resolve));
	let held: () => void = () => {};
	const asked = new Promise<void>((resolve) => (held = resolve));
	// The describe carries a query, and a string glob is matched against the whole URL.
	await page.route(`**/api/catalog/v1/table/${TABLE}/describe?*`, async (route) => {
		held();
		await released;
		await route.continue();
	});
	// Past the read layer's reuse window, so the return reads again whatever the machine's pace.
	await page.clock.fastForward(2000);
	await page
		.getByRole('navigation', { name: 'Breadcrumb' })
		.getByRole('link', { name: 'acme', exact: true })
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

test('set a column property merges one key (#74 tail)', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Properties');
	await section.getByLabel('Column for properties').click();
	await page.getByRole('option', { name: 'id', exact: true }).click();
	// the seeded field metadata { unit: "count" } renders as a deletable chip
	await expect(section).toContainText('unit=count');
	await section.getByLabel('Column property key').fill('pii');
	await section.getByLabel('Column property value').fill('false');
	await section.getByRole('button', { name: 'Set', exact: true }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/update_field_metadata`))
		.toEqual({ updates: [{ path: 'id', metadata: { pii: 'false' }, replace: false }] });
});

test('delete a column property posts a null-valued key (#74 tail)', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Properties');
	await section.getByLabel('Column for properties').click();
	await page.getByRole('option', { name: 'id', exact: true }).click();
	await section.getByRole('button', { name: 'Delete column property unit' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/update_field_metadata`))
		.toEqual({ updates: [{ path: 'id', metadata: { unit: null }, replace: false }] });
});

test('deleting a tag waits for its name, typed, then posts (#74/#113)', async ({ page }) => {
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

test('move a tag to another version (#74)', async ({ page }) => {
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

test('create a branch from a version, in the dialog its action opens (#74, #901)', async ({
	page,
}) => {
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

test('deleting a branch waits for its name, typed, then posts (#74/#113)', async ({ page }) => {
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

test('the schema diff names each column added, removed or changed between two versions (#901)', async ({
	page,
}) => {
	// The two sides are the spec's describe at each version; the stand-in answers by the version asked.
	const schemas: Record<number, unknown[]> = {
		2: [
			{ name: 'id', type: 'int64', nullable: false },
			{ name: 'legacy', type: 'int32', nullable: true },
			{ name: 'score', type: 'float', nullable: true },
		],
		3: [
			{ name: 'id', type: 'int64', nullable: false },
			{ name: 'score', type: 'double', nullable: true },
			{ name: 'caption', type: 'utf8', nullable: true },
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
	// id is the same on both sides, so the diff holds three rows under its head and no row for it.
	await expect(diff.getByRole('row')).toHaveCount(4);
	// Columns are matched by name, and the page says so where a rename would be read as two changes.
	await expect(page.getByText('a renamed column shows as one removed and one added')).toBeVisible();
});

test('a deleted branch the catalog keeps is listed with its deadline and restored (ADR 0229)', async ({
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

test('surfaces the Lance file format badge (#78)', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await expect(page.getByTestId('table-stats')).toContainText('Lance, storage version 2.2');
});

// --- labels (ADR 0211): the owner attaches the labels the table's project defines ---

/** The table's warehouse `db1` in project `acme`, and the labels `acme` defines, in the mock's label
 *  store, which answers them as the table's describe's `available`. */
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
				// A namespace-only label is not offered on a table.
				{ project: 'acme', name: 'zone', scope: ['namespace'], kind: 'free_text' },
			],
		},
	});
}

test('an owner attaches a label its project defines on the overview, and removes it', async ({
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

	// An enumerated label takes one of its allowed values.
	await labels.getByLabel('Label to add').click();
	await page.getByRole('option', { name: 'sensitivity' }).click();
	await expect(labels.getByRole('button', { name: 'Add label' })).toBeDisabled();
	await labels.getByLabel('Label value').click();
	await page.getByRole('option', { name: 'restricted' }).click();
	await labels.getByRole('button', { name: 'Add label' }).click();
	await expect(labels.getByRole('listitem')).toHaveText(['pii', 'sensitivity=restricted']);

	await labels.getByRole('button', { name: 'Remove label pii' }).click();
	await expect(labels.getByRole('listitem')).toHaveText(['sensitivity=restricted']);
});

test('an owner who is no member of the project is offered what its describe makes available', async ({
	page,
}) => {
	await seedLabels(page);
	// The project's own definitions door refuses a non-member (404), and the registry shows no
	// warehouse: the add form is fed by the table's own describe alone.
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
		'Denied: attaching a label on this table needs its owner’s access (can_label).',
	);
	await expect(labels).toContainText('This table carries no label.');
});

test('a table the catalog says lies in no project shows no labels block', async ({ page }) => {
	// The mock answers the label doors 400 for the estate's own warehouse, as the catalog does for the
	// warehouse its settings name; the console holds no copy of that name and reads the answer.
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

// --- the data contract (ADR 0212): the overview shows the ODCS document the table holds ---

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

// --- #85 danger zone: drop / deregister (AlertDialog confirm) + rename (navigates) ---

test('a drop waits for the table’s name, typed, closes, and the registry row is gone (#85, #901)', async ({
	page,
}) => {
	// The table's warehouse — the first segment of its id — keeps drops for an hour, so the dialog
	// names a deadline, not "permanently".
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
	// the post-drop world the registry re-lists after navigation
	await seed(page, { 'GET /v1/table': { tables: ['db1$other'] } });
	const danger = await openSetting(page, 'Rename, protect or drop');
	await danger.getByRole('button', { name: 'Drop table' }).click();
	// The confirm is the portalled design-system dialog — drive it by role, not the trigger section.
	const dialog = page.getByRole('alertdialog', { name: 'Drop table t' });
	await expect(dialog).toContainText('This drops db1$t');
	await expect(dialog).toContainText(
		/recoverable until \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC([+-]\d{2}:\d{2})?/,
	);
	await expect(dialog).not.toContainText('permanently');
	await expect(dialog.getByRole('button', { name: 'Drop table' })).toBeDisabled();
	await dialog.getByLabel('Type t to confirm').fill('t');
	await dialog.getByRole('button', { name: 'Drop table' }).click();
	// The exact wire path, %24-encoded id included — poll, don't race the request.
	await expect.poll(() => callTo(page, `/v1/table/${TABLE}/drop`)).toBeDefined();
	// The dialog must CLOSE after the drop — a still-open dialog keeps the destructive action armed
	// for a second, confirm-free fire (the NamespaceRegistry audit fix, copied here).
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	// The id no longer names a table — back to the registry, where the dropped row is gone.
	await expect(page).toHaveURL(/\/projects\/acme\?tab=tables$/);
	await expect(page.getByRole('link', { name: 'other', exact: true })).toBeVisible();
	await expect(page.getByRole('link', { name: 't', exact: true })).toHaveCount(0);
});

test('a table dropped from its danger zone leaves the sidebar’s tree, which listed it', async ({
	page,
}) => {
	// A table inside a namespace, so the tree lists it under the namespace it opened to.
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
	// The catalog's world after the drop, seeded while the drop is in flight.
	await page.route(`**/api/catalog/v1/table/${NESTED}/drop`, async (route) => {
		await seed(page, { 'GET /v1/namespace/db1%24ns/table/list': { tables: ['u'] } });
		await route.continue();
	});
	await page.goto(`/projects/acme/tables/${NESTED}`);
	const tree = page.getByTestId('project-tree');
	const row = (name: string) => tree.getByRole('treeitem', { name, exact: true });
	// The page's table is the selected row, every level above it opened to it.
	await expect(row('t')).toHaveAttribute('aria-current', 'page');
	await expect(row('t')).toHaveAttribute('aria-selected', 'true');
	// Held open by the reader (closed and opened again from the keyboard), so they stay open once the
	// page leaves the table.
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
	await expect(page).toHaveURL(/\/projects\/acme\?tab=tables$/);
	await expect(row('u')).toBeVisible();
	await expect(row('t')).toHaveCount(0);
});

test('deregister confirms in its own words, once the table’s name is typed (#85)', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await (
		await openSetting(page, 'Rename, protect or drop')
	)
		.getByRole('button', { name: 'Deregister' })
		.click();
	const dialog = page.getByRole('alertdialog', { name: 'Deregister table t' });
	await expect(dialog).toContainText('Its data stays where it is'); // deregister ≠ drop, stated honestly
	await dialog.getByLabel('Type t to confirm').fill('t');
	await dialog.getByRole('button', { name: 'Deregister', exact: true }).click();
	await expect.poll(() => callTo(page, `/v1/table/${TABLE}/deregister`)).toBeDefined();
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	await expect(page).toHaveURL(/\/projects\/acme\?tab=tables$/);
});

test('cancelling the danger-zone confirm never posts (#85)', async ({ page }) => {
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
	// still on the detail page — nothing was dropped
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/db1%24t$/);
});

test('a refused drop says so in its dialog and stays on the page (#85)', async ({ page }) => {
	// Deny like the catalog's FGA gate (can_drop) does for a non-owner.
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

test('rename posts {new_table_name} and navigates to the renamed detail (#85)', async ({
	page,
}) => {
	await seed(page, RENAMED_ROUTES);
	await page.goto('/projects/acme/tables/db1%24t');
	const danger = await openSetting(page, 'Rename, protect or drop');
	await danger.getByLabel('Rename table to').fill('t2');
	await danger.getByRole('button', { name: 'Rename' }).click();
	// The exact wire body: the catalog's RenameTableRequest carries new_table_name (namespace kept).
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/rename`))
		.toEqual({ new_table_name: 't2' });
	// success navigates to the renamed table's detail (the old id no longer exists)
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/db1%24t2$/);
	await expect(page.getByRole('heading', { name: 'db1 › t2' })).toBeVisible();
});

test('a 409 rename surfaces "already exists" and stays on the page (#85)', async ({ page }) => {
	// The catalog answers 409 when the destination id is taken — the page must say so (not the generic
	// detail passthrough) and must NOT navigate: the source table still exists under its old id.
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

test('the protection toggle sits beside the drop, reads the flag and sets it (#901)', async ({
	page,
}) => {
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

test('clearing the protection waits for the table’s name, typed; one press sends nothing (#901)', async ({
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

test('a refused clear of the protection says so in its dialog, and the switch stays on (#901)', async ({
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

test('a refused protection write leaves the switch at the table’s own state (#901)', async ({
	page,
}) => {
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

// --- #85 row ops: update / delete by SQL predicate ---

test('update rows posts the exact {predicate, updates} wire body and surfaces the count (#85)', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Update or delete rows');
	await section.getByLabel('Row filter').fill('id > 3');
	await section.getByLabel('Column 1', { exact: true }).fill('name');
	await section.getByLabel('New value 1').fill("'x'");
	await section.getByRole('button', { name: 'Update rows' }).click();
	// UpdateTableRequest on the wire: updates = [[column, expression], …] pairs + the predicate.
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/update`))
		.toEqual({ predicate: 'id > 3', updates: [['name', "'x'"]] });
	// updated_rows + version are REQUIRED on the wire — the affected-row count surfaces
	await expect(section).toContainText('Updated 2 rows → v4.');
});

test('a half-filled column and new value blocks the update with an inline hint (#85)', async ({
	page,
}) => {
	// A half-filled pair must BLOCK, not be silently dropped — else the write that fires differs from
	// the form on screen (audit 2026-07-23).
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Update or delete rows');
	const update = section.getByRole('button', { name: 'Update rows' });
	await section.getByLabel('Column 1', { exact: true }).fill('name');
	// column without expression → disabled + the hint names the problem
	await expect(update).toBeDisabled();
	await expect(section).toContainText('A column is missing its new value');
	// completing the pair clears the block; nothing was ever posted while blocked
	await section.getByLabel('New value 1').fill("'x'");
	await expect(update).toBeEnabled();
	await expect(section.getByText('A column is missing its new value')).toHaveCount(0);
	expect(await callTo(page, `/v1/table/${TABLE}/update`)).toBeUndefined();
	// a SECOND, half-filled pair re-blocks even though pair 1 is complete
	await section.getByRole('button', { name: '+ add a column' }).click();
	await section.getByLabel('New value 2').fill('true');
	await expect(update).toBeDisabled();
	await expect(section).toContainText('A column is missing its new value');
});

test('update with an empty predicate asks for the table name and omits the key (all rows) (#85)', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Update or delete rows');
	await section.getByLabel('Column 1', { exact: true }).fill('flag');
	await section.getByLabel('New value 1').fill('true');
	await section.getByRole('button', { name: 'Update rows' }).click();
	// every row is rewritten, so the update waits for the table's name, typed
	expect(await callTo(page, `/v1/table/${TABLE}/update`)).toBeUndefined();
	const confirm = page.getByRole('alertdialog');
	await confirm.getByLabel(/Type .* to confirm/).fill('t');
	await confirm.getByRole('button', { name: 'Update every row' }).click();
	// no predicate key at all — an empty-string predicate is not the same wire contract
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/update`))
		.toEqual({ updates: [['flag', 'true']] });
});

test('delete rows waits for the table name, typed, and posts {predicate} only (#85)', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Update or delete rows');
	await section.getByLabel('Row filter').fill('id = 9');
	await section.getByRole('button', { name: 'Delete rows' }).click();
	// opening the confirmation writes nothing; its action is armed only by the table's name
	expect(await callTo(page, `/v1/table/${TABLE}/delete`)).toBeUndefined();
	const confirm = page.getByRole('alertdialog');
	await expect(confirm.getByRole('button', { name: 'Delete rows' })).toBeDisabled();
	await confirm.getByLabel(/Type .* to confirm/).fill('t');
	await confirm.getByRole('button', { name: 'Delete rows' }).click();
	// DeleteFromTableRequest on the wire: predicate REQUIRED, nothing else
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/delete`))
		.toEqual({ predicate: 'id = 9' });
	// the delete wire has no row count — the new version is surfaced honestly instead
	await expect(section).toContainText('Deleted rows matching the predicate → v5.');
	// A second delete asks for the name again: what was typed for the first does not arm it.
	await expect(confirm).toHaveCount(0);
	await section.getByRole('button', { name: 'Delete rows' }).click();
	await expect(confirm.getByLabel(/Type .* to confirm/)).toHaveValue('');
	await expect(confirm.getByRole('button', { name: 'Delete rows' })).toBeDisabled();
});

test('a 403 row update renders the writer-denied state (#85)', async ({ page }) => {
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

// --- #85 backfill_column: a spec-wired op the DEPLOYED backend does not implement ---
//
// Two specs used to live here, and they drove the button through the mock catalog to a seeded
// `{job_id: "j1"}`. That fixture was the whole problem: `alter_table_backfill_columns` is one of the
// six ops stubbed in the native `dir` backend the chart pins, so the real catalog answers 501 for
// every caller on every table — the suite was green about a control that could
// only ever error in the estate. Both are replaced by the one assertion that is true of the deployed
// system: the affordance stays visible, carries its reason, and reaches no catalog.

test('the backfill affordance is shown gated, and reaches no catalog (#85)', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Columns');
	const backfill = section.getByRole('button', { name: 'Backfill id' });

	// Shown, never hidden — hiding it would teach the reader the capability does not exist.
	await expect(backfill).toBeVisible();
	// Gated by the design system's GatedAction: `aria-disabled` on the button, never `disabled`, so the
	// control keeps hover + focus and its reason stays reachable.
	await expect(backfill).toHaveAttribute('aria-disabled', 'true');

	await backfill.click({ force: true });

	// No editor opens, and nothing is sent: the click is swallowed by the gate.
	await expect(section.getByLabel('backfill id where')).toHaveCount(0);
	await expect.poll(() => callTo(page, `/v1/table/${TABLE}/backfill_column`)).toBeUndefined();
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
	// Every request the page sends for the table, served or not: the mock's ledger records only what
	// it answers, which could not show a data door it was never asked to serve.
	const sent: string[] = [];
	page.on('request', (req) => {
		const path = new URL(req.url()).pathname;
		if (path.startsWith('/api/catalog/') && path.includes('db1%24fresh'))
			sent.push(path.replace('/api/catalog', ''));
	});
	await page.goto('/projects/acme/tables/db1%24fresh');
	const state = page.getByTestId('declared-table');
	await expect(state).toContainText('Declared, waiting for its first write');
	// No tab, no schema write, no unreachable-catalog state: one state, and the one write that lands.
	await expect(page.getByRole('tab')).toHaveCount(0);
	await expect(page.getByText('Catalog unreachable')).toHaveCount(0);
	await expect(page.getByRole('button', { name: 'Add column' })).toHaveCount(0);
	expect(sent).toEqual(['/v1/table/db1%24fresh/describe']);
	await state.getByLabel('First rows, as a JSON array of objects').fill('[{"id": 1}]');
	await state.getByRole('button', { name: 'Write first rows' }).click();
	await expect.poll(() => created).toEqual(['POST']);
});

// --------------------------------------------------------------------------- //
// #75 recovery — the undrop surface. It shipped with a `data-testid` and no test
// at all: a destructive-recovery affordance, racing a real expiry deadline,
// reachable only from a dropped table's 404, and never once driven.
// --------------------------------------------------------------------------- //

const GONE = 'db1%24dropped';
const TRASH_ENTRY = {
	kind: 'table',
	id: 'db1$dropped',
	uuid: '7c1d2e3f-0000-4000-8000-000000000075',
	location: 's3://lance-catalog/db1$dropped',
	dropped_by: 'CiQwOGE4Njg0Yi1kYjg4LTRiNzMtOTBhOS0zY2QxNjYxZjU0MzESBWxvY2Fs',
	dropped_at: '2026-08-01T09:15:00Z',
	expires_at: '2026-08-08T09:15:00Z',
};

/** `describe` 404s for a dropped (deregistered) table. */
const notRegistered: Record<string, unknown> = {
	[`POST /v1/table/${GONE}/describe`]: { status: 404, body: { detail: 'Table not found' } },
};

/** A dropped table whose trash record still exists. */
const droppedRoutes = (): Record<string, unknown> => ({
	...notRegistered,
	[`GET /management/v1/table/${GONE}/tasks`]: { trash: [TRASH_ENTRY] },
});

test('a dropped-but-recoverable table offers undrop, with the real deadline (#75)', async ({
	page,
}) => {
	await seed(page, droppedRoutes());
	await page.goto(`/projects/acme/tables/${GONE}`);

	const panel = page.getByRole('region', { name: /still recoverable/ });
	await expect(panel).toBeVisible();
	await expect(panel).toContainText('still recoverable');
	// The location is what recovery re-registers — it must be shown, not implied.
	await expect(panel).toContainText('s3://lance-catalog/db1$dropped');
	// The deadline is the whole point of the surface: a date and time the user can act before.
	await expect(panel).toContainText('recoverable until 2026-08-08 09:15:00 UTC');
	// …and the dropper is shown by its full id, with a control that copies it: there is no identity
	// directory to resolve it against, so the id is what a person reads and pastes.
	await expect(panel).toContainText(TRASH_ENTRY.dropped_by);
	await expect(panel.getByRole('button', { name: `Copy ${TRASH_ENTRY.dropped_by}` })).toBeVisible();
});

test('an unreadable trash record is NAMED, never rendered as "your data is gone" (#147)', async ({
	page,
}) => {
	// A FAILED read is not an absence. The catalog answers 404 when there is no trash record the
	// caller may see, so any other refusal, a 5xx or an unreachable catalog is an anomaly, and an
	// anomaly must not be reported to the owner of a recoverable table as a verdict.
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
	// The upstream's own words, VERBATIM — a synthesised "HTTP {status}" would print "HTTP 0" for the
	// most likely failure of all (an unreachable catalog).
	await expect(panel).toContainText('trash store unreachable');
	// …and it must NOT claim the drop was destructive.
	await expect(panel).not.toContainText('The catalog registers no table by this name');
});

test('undrop posts to the catalog and re-registers the table (#75)', async ({ page }) => {
	await seed(page, {
		...droppedRoutes(),
		[`POST /management/v1/table/${GONE}/undrop`]: { id: ['db1', 'dropped'] },
	});
	await page.goto(`/projects/acme/tables/${GONE}`);
	await expect(page.getByRole('region', { name: /still recoverable/ })).toBeVisible();

	// The write must not have fired before the click — this is a recovery, not an auto-heal.
	expect(await callTo(page, `/management/v1/table/${GONE}/undrop`)).toBeUndefined();
	await page.getByRole('button', { name: 'Undrop this table' }).click();
	await expect
		.poll(async () => await callTo(page, `/management/v1/table/${GONE}/undrop`))
		.not.toBeUndefined();
});

test('a REFUSED undrop shows the catalog reason verbatim and keeps the panel (#75)', async ({
	page,
}) => {
	await seed(page, {
		...droppedRoutes(),
		[`POST /management/v1/table/${GONE}/undrop`]: {
			status: 403,
			body: { detail: 'can_delete required on table:db1$dropped' },
		},
	});
	await page.goto(`/projects/acme/tables/${GONE}`);
	await page.getByRole('button', { name: 'Undrop this table' }).click();

	// Verbatim: an expired grace period reads differently from a permission denial, and the user
	// has to be able to tell which one they hit.
	await expect(page.getByTestId('undrop-problem')).toContainText('can_delete required');
	// The panel SURVIVES the refusal — a failed recovery must not hide the way to retry it.
	await expect(page.getByRole('region', { name: /still recoverable/ })).toBeVisible();
});

test('a table with no trash record offers no recovery it cannot deliver (#75)', async ({
	page,
}) => {
	// No trash record is seeded, so the mock answers the trash door as the catalog does: 404 with its
	// problem body. That is a definite answer (never dropped, dropped destructively, or not the
	// caller's to see), not a read failure.
	await seed(page, notRegistered);
	await page.goto(`/projects/acme/tables/${GONE}`);

	await expect(page.getByRole('region', { name: /still recoverable/ })).toHaveCount(0);
	await expect(page.getByText('The catalog registers no table by this name')).toBeVisible();
	await expect(page.getByText('Could not read this table')).toHaveCount(0);
});

// NOT TESTED HERE, deliberately: "a live table never probes /tasks". The recovery probe is gated
// on a 404 (TableDetail.svelte), and that gating is real — but this harness cannot FALSIFY it. The
// mock ledger records a route only when it serves one, and every attempt to make the negative bite
// (seeding the path, removing the `notInCatalog` guard from the component) left the test green. An
// assertion that survives the removal of the thing it asserts is decoration, so it is gone rather
// than sitting here looking like coverage. Closing it needs a ledger that records unmatched
// requests too — a harness change, not a spec one.

// --- #901 plain words: no page says what only the catalog's own code calls things ---

test('no page shows "rung", "door", "registry record" or "links to follow" (#901)', async ({
	page,
}) => {
	const INTERNAL = /\b(rungs?|doors?)\b|registry record|links to follow/i;
	const said = async (where: string): Promise<void> => {
		const text = await page.locator('body').innerText();
		expect(text.match(INTERNAL)?.[0] ?? null, `on ${where}`).toBeNull();
	};
	for (const path of [
		'/',
		'/projects/acme',
		'/projects/acme?tab=tables',
		'/projects/acme/members',
		'/projects/acme/roles',
		'/projects/acme/access',
		'/projects/acme/activity',
		'/projects/acme/warehouses/db1',
		'/projects/acme/namespaces/db1%24gone',
		'/projects/acme/tables/db1%24gone',
	]) {
		await page.goto(path);
		await expect(page.locator('#main-content')).not.toBeEmpty();
		await page.waitForLoadState('networkidle');
		await said(path);
	}
	await page.goto('/projects/acme/tables/db1%24t');
	for (const tab of ['overview', 'preview', 'versions', 'lineage', 'connect', 'access']) {
		await page.getByRole('tab', { name: tab }).click();
		await page.waitForLoadState('networkidle');
		await said(`the table's ${tab} tab`);
	}
	for (const item of [
		'Columns',
		'Properties',
		'Add rows',
		'Update or delete rows',
		'Indexes',
		'Maintenance policy',
		'Rename, protect or drop',
	]) {
		const panel = await openSetting(page, item);
		await expect(panel).toBeVisible();
		await said(`the table's ${item} setting`);
		await page.keyboard.press('Escape');
		await expect(panel).toBeHidden();
	}
});
