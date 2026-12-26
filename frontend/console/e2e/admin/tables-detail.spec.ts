import { expect, test, type Locator, type Page, type Route } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { catalogDown, catalogUp } from '../outage';
import { SELF_VIEW_PATH } from '../mock-permissions';
import { tableSize, tableStats } from '../table-figures';
import { warehouse } from '../warehouse';

// A table's page and its writes, against the mock catalog, which records each bearer's requests for the tests to check.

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
	[`POST /v1/table/${TABLE}/stats`]: tableStats(100, 1),
	[`POST /v1/table/${TABLE}/tags/list`]: { tags: { blessed: { version: 2, manifestSize: 512 } } },
	[`POST /v1/table/${TABLE}/branches/list`]: {
		branches: { dev: { createAt: 1_700_000_100, manifestSize: 1024, parentVersion: 1 } },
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
	[`POST /v1/table/${TABLE}/version/delete`]: { deleted_count: 1 },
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
	'POST /v1/table/db1%24t2/stats': tableStats(100),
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
	await expect(page.getByTestId('version-list')).toBeVisible();
}

/** Picks an option of `select`. Its list is drawn outside its dialog, and the list of versions behind has options too. */
async function pick(page: Page, select: Locator, option: RegExp): Promise<void> {
	await select.click();
	await page.locator('[data-slot="select-content"]').getByRole('option', { name: option }).click();
}

const toast = (page: Page): Locator => page.locator('[data-sonner-toast]');

test('each tab names the panel it opens, and Versions holds the table’s branches and tags', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await expect(page.getByRole('heading', { name: 'db1 › t' })).toBeVisible();
	// Only the open tab's panel is on the page, so only that tab may have `aria-controls`.
	for (const tab of await page.getByRole('tab').all()) {
		const panel = await tab.getAttribute('aria-controls');
		if (panel !== null) await expect(page.locator(`[id="${panel}"]`)).toHaveCount(1);
	}
	await openHistory(page);
	const branches = page.getByRole('list', { name: 'Branches', exact: true });
	await expect(branches.getByRole('listitem')).toHaveText(['main', 'dev 1 KiB']);
	await expect(page.getByRole('list', { name: 'Tags' })).toContainText(/blessed\s*names v2/);
});

test('a person tags the version they chose', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	await page.getByRole('option', { name: 'v3' }).click();
	await page.getByTestId('version-panel').getByRole('button', { name: 'Tag', exact: true }).click();
	const dialog = page.getByRole('dialog', { name: 'Tag version 3' });
	await dialog.getByLabel('Tag name').fill('release-1');
	await dialog.getByRole('button', { name: 'Create tag' }).click();
	await expect(dialog).toBeHidden();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/tags/create`))
		.toEqual({ tag: 'release-1', version: 3 });
});

test('a restore says that nothing is lost, and writes the version once it is confirmed', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	await page.getByRole('option', { name: 'v2' }).click();
	await page
		.getByTestId('version-panel')
		.getByRole('button', { name: 'Restore', exact: true })
		.click();
	const dialog = page.getByRole('alertdialog', { name: 'Restore version 2' });
	await expect(dialog).toContainText(
		'A new version is written with the data and the columns of v2',
	);
	await expect(dialog).toContainText('v3 and every other version stay, so nothing is lost.');
	// Opening the dialog sends nothing.
	expect(await callTo(page, `/v1/table/${TABLE}/restore`)).toBeUndefined();
	await dialog.getByRole('button', { name: 'Restore v2' }).click();
	await expect(toast(page)).toContainText('Restored v2');
	await expect(dialog).toHaveCount(0);
	expect(await bodyOf(page, `/v1/table/${TABLE}/restore`)).toEqual({ version: 2 });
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
	await section.getByLabel('Rows to add').fill('[{ "id": 9, "name": "z" }]');
	await section.getByRole('button', { name: 'Add rows' }).click();
	await expect.poll(() => sent.length).toBe(1);

	// A read would have timed out by now; a write is still waited for.
	await page.clock.runFor(PAST_A_POLLS_TIMEOUT_MS);
	await expect(section.getByRole('button', { name: 'Adding…' })).toBeVisible();
	// Meanwhile an Escape neither closes its panel nor asks about what was typed.
	await page.keyboard.press('Escape');
	await page.clock.runFor(WRITE_TIMEOUT_MS);
	await expect(section.getByRole('alert')).toHaveText(
		'Not confirmed: the catalog did not answer, so the rows may have been added. Trying again is safe: it is done once.',
	);
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	await held?.abort().catch(() => undefined);
	await section.getByRole('button', { name: 'Try again' }).click();
	await expect(section).toContainText('Added 1 row.');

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

/** The part of the Old versions panel that removes some now. */
async function openCleanUp(page: Page): Promise<Locator> {
	return (await openSetting(page, 'Old versions')).getByRole('region', {
		name: 'Remove old versions now',
	});
}

test('a clean-up names the versions that would go and the one a tag keeps, waits for the table’s name, and removes those alone', async ({
	page,
}) => {
	const remove = `/v1/table/${TABLE}/version/delete`;
	await seed(page, {
		[`POST /management/v1/table/${TABLE}/maintenance/preview`]: {
			current_version: 6,
			total_versions: 6,
			eligible_versions: [1, 2, 4],
			protected_tags: { blessed: 3 },
			retention_days: null,
			retain_versions: 2,
		},
		[`POST ${remove}`]: {
			status: 409,
			body: { code: 19, detail: "tag 'late' at version 4 pins a version in the range" },
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const cleanUp = await openCleanUp(page);
	await cleanUp.getByLabel('But keep the newest').fill('2');
	await cleanUp.getByRole('button', { name: 'Show which would go' }).click();
	await expect(cleanUp.getByTestId('versions-to-go')).toHaveText(
		'3 versions of 6 would go: v1, v2 and v4. A tag keeps v3 (blessed).',
	);
	expect(await bodyOf(page, `/management/v1/table/${TABLE}/maintenance/preview`)).toEqual({
		retention_days: null,
		retain_versions: 2,
	});

	await cleanUp.getByRole('button', { name: 'Remove 3 versions…' }).click();
	const confirm = page.getByRole('alertdialog', { name: 'Remove 3 old versions of t' });
	await expect(confirm).toContainText('v1, v2 and v4 can then no longer be read or restored');
	await expect(confirm.getByRole('button', { name: 'Remove for good' })).toBeDisabled();
	// Opening the dialog sends nothing.
	expect(await callTo(page, remove)).toBeUndefined();
	await confirm.getByLabel('Type t to confirm').fill('t');
	await confirm.getByRole('button', { name: 'Remove for good' }).click();
	await expect(confirm.getByRole('alert')).toHaveText(
		'Nothing was removed: a tag or a branch holds one of them now. Look again at which would go.',
	);

	await seed(page, { [`POST ${remove}`]: { deleted_count: 3 } });
	await confirm.getByRole('button', { name: 'Remove for good' }).click();
	await expect(cleanUp).toContainText('Removed 3 versions.');
	// Each range ends before its second number.
	expect(await bodyOf(page, remove)).toEqual({
		ranges: [
			{ start_version: 1, end_version: 3 },
			{ start_version: 4, end_version: 5 },
		],
	});
});

test('a bound changed after its preview offers no removal until it is previewed again', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const cleanUp = await openCleanUp(page);
	const keep = cleanUp.getByLabel('But keep the newest');
	const remove = cleanUp.getByRole('button', { name: 'Remove 1 version…' });
	await keep.fill('10');
	await cleanUp.getByRole('button', { name: 'Show which would go' }).click();
	await expect(remove).toBeVisible();
	// What was shown belongs to the old bound.
	await keep.fill('1');
	await expect(remove).toHaveCount(0);
	await expect(cleanUp.getByTestId('versions-to-go')).toHaveCount(0);
	await cleanUp.getByRole('button', { name: 'Show which would go' }).click();
	await expect(remove).toBeVisible();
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
	const cleanUp = await openCleanUp(page);
	const keep = cleanUp.getByLabel('But keep the newest');
	const look = cleanUp.getByRole('button', { name: 'Show which would go' });
	await keep.fill('2');
	await look.click();
	await asked;
	await keep.fill('1');
	release();
	await expect
		.poll(() => callTo(page, `/management/v1/table/${TABLE}/maintenance/preview`))
		.toBeDefined();
	await expect(look).toBeEnabled();
	await expect(cleanUp.getByTestId('versions-to-go')).toHaveCount(0);
});

// In a year that is past, because a moment of this year prints without it.
const RUN_AT = '2023-12-01T10:00:00Z';

test('the maintenance card says for how long versions are kept, that runs failed, and what waits for a job of one’s own', async ({
	page,
}) => {
	await seed(page, {
		[`GET /management/v1/table/${TABLE}/tasks`]: {
			trash: [],
			maintenance: {
				attempted_at: RUN_AT,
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
					evaluated_at: '2023-12-01T09:00:00Z',
					compaction: { candidate_fragments: 12, fragments: 40, tasks: 2 },
					indices: [
						{ name: 'id_idx', index_type: 'BTREE', segments: 2, unindexed_rows: 500 },
						{ name: 'vec_idx', index_type: 'IVF_FLAT', segments: 6, unindexed_rows: 0 },
					],
					jobs: [
						{
							table: decodeURIComponent(TABLE),
							operation: 'optimize_indices',
							options: { index_names: ['id_idx'] },
						},
						{
							table: decodeURIComponent(TABLE),
							operation: 'optimize_indices',
							options: { index_names: ['vec_idx'], num_indices_to_merge: 6 },
						},
						{
							table: decodeURIComponent(TABLE),
							operation: 'compact',
							options: { target_rows_per_fragment: 1048576 },
						},
					],
				},
			],
			page_token: null,
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const health = page.getByRole('region', { name: 'Maintenance' });
	const kept =
		'A version is kept for 7 days, and the newest 5 whatever their age. The newest version stays, and so does one that a tag names or a branch starts from.';
	await expect(health.getByTestId('health-policy')).toHaveText(
		`Old versions ${kept} Its own policy applies.`,
	);
	await expect(health.getByTestId('health-last-pass')).toHaveText(
		'Last run 1 Dec 2023, 10:00. It failed, as did the 2 runs before it. The pass did not finish.',
	);
	await expect(health.getByTestId('health-due').getByRole('paragraph')).toHaveText([
		'A compaction would rewrite 12 of its 40 files.',
		'The index id_idx does not cover 500 newer rows.',
		'The index vec_idx is in 6 parts, which every search reads.',
		'As counted at v3.',
	]);
	await expect(health.getByLabel('The calls of your job')).toHaveText(
		[
			'# ds is this table, opened as the Connect tab shows',
			'ds.optimize.optimize_indices(index_names=["id_idx"])',
			'ds.optimize.optimize_indices(index_names=["vec_idx"], num_indices_to_merge=6)',
			'ds.optimize.compact_files(target_rows_per_fragment=1048576)',
		].join(' '),
	);
	// The policy is changed from the Settings menu.
	await expect(health.getByTestId('health-policy').getByRole('button')).toHaveCount(0);
	const settings = await openSetting(page, 'Old versions');
	await expect(settings.getByTestId('kept-for')).toHaveText(kept);
	await expect(settings.getByRole('button', { name: 'Edit' })).toBeVisible();
});

for (const { what, run, words } of [
	{
		what: 'removed old versions',
		run: { outcome: 'ok', last_removal: { at: RUN_AT, versions: 4, bytes: 2048 } },
		words: 'It removed 4 old versions, which freed 2 KiB.',
	},
	{
		what: 'found nothing to remove, where an earlier one had',
		run: { outcome: 'ok', last_removal: { at: '2023-11-24T10:00:00Z', versions: 0, bytes: 512 } },
		words:
			'There was nothing to remove. It last removed something on 24 Nov 2023, 10:00: files that no version used, which freed 512 B.',
	},
	{
		what: 'left the table alone',
		run: {
			outcome: 'declined',
			summary: 'maintenance declined the table: its manifest carries flags it does not support',
		},
		words:
			'It left the table alone. Maintenance declined the table: its manifest carries flags it does not support.',
	},
	// A run takes main and each branch in turn, and what stops it on one stops it on no other.
	{
		what: 'removed old versions of main and left a branch alone',
		run: {
			outcome: 'declined',
			summary: 'maintenance declined the branch exp',
			last_removal: { at: RUN_AT, versions: 4, bytes: 2048 },
		},
		words:
			'It removed 4 old versions, which freed 2 KiB, and left the rest alone. Maintenance declined the branch exp.',
	},
	{
		what: 'removed old versions of main and failed on a branch',
		run: {
			outcome: 'failed',
			consecutive_failures: 1,
			summary: 'The pass did not finish.',
			last_removal: { at: RUN_AT, versions: 4, bytes: 2048 },
		},
		words: 'It failed. It removed 4 old versions, which freed 2 KiB. The pass did not finish.',
	},
])
	test(`a last run that ${what} says so`, async ({ page }) => {
		await seed(page, {
			[`GET /management/v1/table/${TABLE}/tasks`]: {
				trash: [],
				maintenance: {
					attempted_at: RUN_AT,
					summary: 'The last maintenance pass completed.',
					consecutive_failures: 0,
					...run,
				},
			},
		});
		await page.goto('/projects/acme/tables/db1%24t');
		await expect(page.getByTestId('health-last-pass')).toHaveText(
			`Last run 1 Dec 2023, 10:00. ${words}`,
		);
	});

test('a reader who may not maintain a table is told that, not that nothing waits', async ({
	page,
}) => {
	// The due list leaves out the tables its reader may not maintain.
	await page.request.post(`${MOCK_CATALOG}/__mock/permissions`, {
		data: { bearer: token, deny: ['can_maintain'] },
	});
	await page.goto('/projects/acme/tables/db1%24t');
	await expect(page.getByTestId('health-due')).toHaveText(
		'For your own job What waits is shown to those who may maintain the table.',
	);
});

test('a table without a policy of its own shows whose policy governs it, and what that keeps', async ({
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
	await expect(inForce).toContainText('Every version is kept.');
	await expect(inForce).toContainText('The policy of project acme applies.');
	const section = await openSetting(page, 'Old versions');
	await expect(section).toContainText('The policy of project acme applies.');
	await expect(section.getByRole('button', { name: 'Set a policy for this table' })).toBeVisible();
	await expect(section.getByRole('button', { name: 'Edit' })).toHaveCount(0);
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
	await expect(page.getByTestId('health-policy')).toContainText(
		'For how long they are kept could not be read right now.',
	);
	const policy = await openSetting(page, 'Old versions');
	await expect(policy).toContainText('The policy could not be read right now');
	await expect(policy.getByRole('button', { name: /^(Edit|Set a policy)/ })).toHaveCount(0);
	await page.keyboard.press('Escape');
	const indexes = await openSetting(page, 'Indexes');
	await expect(indexes).toContainText('The indexes could not be read right now');
	await expect(indexes).not.toContainText('No indexes');

	await page.goto('/projects/acme/tables/db1%24t?tab=versions');
	await expect(page.getByText('The tags could not be read right now.')).toBeVisible();
	await expect(page.getByText('Any other branch could not be read right now.')).toBeVisible();
	await expect(page.getByText(/^No tags/)).toHaveCount(0);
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
		'Old versions…',
		'Rename, protect or drop…',
	]);
	const columns = page.getByRole('menuitem', { name: 'Columns…' });
	await expect(columns).toBeFocused();
	const panel = page.getByRole('dialog', { name: 'Columns' });
	// Bits UI 2.18.1 gives the focus back to the menu for some 20 ms as it opens, and a key pressed then is lost.
	await expect(async () => {
		if (await columns.isVisible()) await columns.press('Enter', { timeout: 1000 });
		await expect(panel).toBeVisible({ timeout: 1000 });
	}).toPass();
	await expect(panel.getByRole('button', { name: 'Rename id' })).toBeVisible();
	await page.keyboard.press('Escape');
	await expect(panel).toBeHidden();
	await expect(page.getByRole('button', { name: 'Settings' })).toBeFocused();
});

test('a column that holds fields opens into them, and a type opens in full', async ({ page }) => {
	const field = (name: string, type: unknown, more = {}) => ({
		name,
		type: typeof type === 'string' ? { type } : type,
		nullable: true,
		...more,
	});
	const box = { type: 'struct', fields: [field('label', 'utf8'), field('score', 'float32')] };
	const boxes = { type: 'list', fields: [field('item', box)] };
	const note = { metadata: { description: 'What was found on the page' } };
	await seed(page, {
		[`POST /v1/table/${TABLE}/describe`]: {
			...DESCRIBE,
			schema: { fields: [field('id', 'int64'), field('boxes', boxes, note)] },
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const rows = page.getByRole('region', { name: 'Schema' }).locator('tbody tr');
	await expect(rows).toHaveCount(2);
	await expect(rows.nth(1)).toContainText('What was found on the page');
	const fields = page.getByRole('button', { name: 'Fields of boxes' });
	await expect(fields).toBeVisible();
	await fields.click();
	await expect(rows).toHaveCount(4);
	await expect(rows.nth(2)).toHaveText(/label\s*utf8\s*Allowed/);

	await rows.nth(1).getByRole('button', { name: 'list<struct · 2 fields>' }).click();
	const whole = ['list', '  item: struct', '    label: utf8', '    score: float32'];
	expect(await page.getByTestId('whole-type').textContent()).toBe(whole.join('\n'));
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

test('saving the table’s properties keeps every property shown', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Properties');
	await section.getByRole('button', { name: 'Add a property' }).click();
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
	await pick(page, dialog.getByLabel('Version'), /^v3 · Rows added · 14 Nov 2023, 22:16$/);
	await dialog.getByRole('button', { name: 'Move tag' }).click();
	await expect(toast(page)).toContainText('Moved the tag blessed to v3');
	expect(await bodyOf(page, `/v1/table/${TABLE}/tags/update`)).toEqual({
		tag: 'blessed',
		version: 3,
	});
});

test('a person creates a branch from a version', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	await page.getByRole('button', { name: 'Create branch' }).click();
	const dialog = page.getByRole('dialog', { name: 'Create a branch' });
	await dialog.getByLabel('Branch name').fill('feature');
	await pick(page, dialog.getByLabel('From version'), /^v2 · /);
	await dialog.getByRole('button', { name: 'Create branch' }).click();
	await expect(toast(page)).toContainText('Created the branch feature');
	await expect(dialog).toBeHidden();
	expect(await bodyOf(page, `/v1/table/${TABLE}/branches/create`)).toEqual({
		name: 'feature',
		from_version: 2,
	});
});

for (const { kind, door, code } of [
	{ kind: 'branch', door: 'branches', code: 23 },
	{ kind: 'tag', door: 'tags', code: 9 },
]) {
	test(`a ${kind} named like another says so in its dialog, and nothing of it is in the next one`, async ({
		page,
	}) => {
		await seed(page, {
			[`POST /v1/table/${TABLE}/${door}/create`]: {
				status: 409,
				body: { code, detail: `${kind} 'dev' already exists` },
			},
		});
		await page.goto('/projects/acme/tables/db1%24t');
		await openHistory(page);
		await page.getByRole('button', { name: `Create ${kind}` }).click();
		const dialog = page.getByRole('dialog', { name: `Create a ${kind}` });
		await dialog.getByLabel(`${kind} name`).fill('dev');
		await pick(page, dialog.getByLabel(/version$/i), /^v2 · /);
		await dialog.getByRole('button', { name: `Create ${kind}` }).click();
		await expect(dialog.getByRole('alert')).toHaveText(`A ${kind} of that name already exists.`);

		await dialog.getByRole('button', { name: 'Cancel' }).click();
		const other = kind === 'tag' ? 'branch' : 'tag';
		await page.getByRole('button', { name: `Create ${other}` }).click();
		const next = page.getByRole('dialog', { name: `Create a ${other}` });
		await expect(next.getByLabel(`${other} name`)).toHaveValue('');
		await expect(next.getByRole('alert')).toHaveCount(0);
	});
}

/** What the catalog answers for a deleted branch that it still keeps. */
const keptBranch = (name: string) => ({
	branches: [
		{
			name,
			parent_branch: null,
			parent_version: 2,
			deleted_at: '2023-11-24T12:00:00Z',
			expires_at: '2099-11-25T12:00:00Z',
		},
	],
	grace_days: 7,
});

test('deleting a branch waits for its name, typed, and says until when it can be restored, with an Undo', async ({
	page,
}) => {
	const deletedList = `POST /management/v1/table/${TABLE}/branches/deleted/list`;
	await seed(page, {
		[`POST /management/v1/table/${TABLE}/branches/restore`]: { restored: ['dev'] },
	});
	// Each write changes what the lists answer.
	await page.route(`**/v1/table/${TABLE}/branches/delete`, async (route) => {
		await seed(page, {
			[deletedList]: keptBranch('dev'),
			[`POST /v1/table/${TABLE}/branches/list`]: { branches: {} },
		});
		await route.continue();
	});
	await page.route(`**/v1/table/${TABLE}/branches/restore`, async (route) => {
		await seed(page, {
			[deletedList]: { branches: [], grace_days: 7 },
			[`POST /v1/table/${TABLE}/branches/list`]: { branches: { dev: { parentVersion: 1 } } },
		});
		await route.continue();
	});
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	await page.getByRole('button', { name: 'Delete branch dev' }).click();
	const dialog = page.getByRole('alertdialog', { name: 'Delete branch dev' });
	await expect(dialog).toContainText('It can be restored for 7 days, until');
	expect(await callTo(page, `/v1/table/${TABLE}/branches/delete`)).toBeUndefined();
	await dialog.getByLabel('Type dev to confirm').fill('dev');
	await dialog.getByRole('button', { name: 'Delete branch' }).click();
	const deleted = toast(page).filter({ hasText: 'Deleted the branch dev' });
	await expect(deleted).toContainText('It can be restored until 25 Nov 2099, 12:00.');
	expect(await bodyOf(page, `/v1/table/${TABLE}/branches/delete`)).toEqual({ name: 'dev' });
	const branches = page.getByRole('list', { name: 'Branches', exact: true });
	await expect(branches.getByRole('listitem')).toHaveText(['main']);

	await deleted.getByRole('button', { name: 'Undo' }).click();
	await expect(toast(page).filter({ hasText: 'Restored the branch dev' })).toBeVisible();
	await expect(branches.getByRole('listitem')).toHaveText([/^main$/, /^dev/]);
	await expect(page.getByRole('list', { name: 'Deleted branches' })).toHaveCount(0);
	expect(await bodyOf(page, `/management/v1/table/${TABLE}/branches/restore`)).toEqual({
		name: 'dev',
	});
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
		[`POST /management/v1/table/${TABLE}/branches/deleted/list`]: keptBranch('team/work'),
		[`POST /management/v1/table/${TABLE}/branches/restore`]: { restored: ['team/work'] },
	});
	await page.goto('/projects/acme/tables/db1%24t');
	await openHistory(page);
	const kept = page.getByRole('list', { name: 'Deleted branches' }).getByRole('listitem');
	await expect(kept).toContainText('team/work');
	await expect(kept).toContainText('deleted, and can be restored until 25 Nov 2099, 12:00');
	await kept.getByRole('button', { name: 'Restore branch team/work' }).click();
	await expect(toast(page)).toContainText('Restored the branch team/work');
	expect(await bodyOf(page, `/management/v1/table/${TABLE}/branches/restore`)).toEqual({
		name: 'team/work',
	});
});

test('a table shows its size, with what of it lies in files, and the version of its Lance file format', async ({
	page,
}) => {
	await seed(page, {
		[`GET /management/v1/table/${TABLE}/size`]: tableSize(3 * 1024 ** 2, {
			inFiles: 2.5 * 1024 ** 2,
		}),
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const stats = page.getByTestId('table-stats');
	await expect(stats).toContainText('3 MiB, of which 2.5 MiB in files');
	await expect(stats).toContainText('Lance, storage version 2.2');
});

/** Puts warehouse `db1` in project `acme` and gives that project its labels. */
async function seedLabels(page: Page): Promise<void> {
	await seed(page, {
		'GET /management/v1/warehouses': {
			warehouses: [warehouse('db1')],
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
	const rights = (await calls(page)).filter((c) => c.path === SELF_VIEW_PATH);
	expect(rights, 'one request asks for every right the page shows').toHaveLength(1);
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
	await expect(set).toContainText('16 Nov 2023, 08:30');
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
		'You may not change the labels of this table: only a modifier or an owner of it may.',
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
			set_at: '2023-11-16T09:30:00Z',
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
	await expect(contract).toContainText('16 Nov 2023, 09:30');
	const rows = contract
		.getByRole('table', { name: 'Columns the contract names' })
		.locator('tbody tr');
	await expect(rows).toHaveCount(3);
	await expect(rows.nth(0)).toHaveText(/id\s*int64\s*yes\s*yes/);
	await expect(rows.nth(1)).toHaveText(/address\s*—\s*no\s*no/);
	await expect(rows.nth(2)).toHaveText(/address\.city\s*string\s*no\s*no/);
});

test('a table holding no contract says so in one line, and names who can set one and where', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const contract = page.getByTestId('table-contract');
	await expect(contract).toContainText(
		"This table holds no contract. A modifier or an owner of it can set one through the catalog's API (contract/set).",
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

const NESTED = 'db1%24ns%24t';

/** Table `t` beside `u`, in namespace `ns` of warehouse `db1`. */
const nestedRoutes = (): Record<string, unknown> => ({
	...Object.fromEntries(
		Object.entries({ ...DETAIL_ROUTES, ...WRITE_ROUTES }).map(([key, value]) => [
			key.replace(TABLE, NESTED),
			value,
		]),
	),
	'GET /management/v1/tables': { tables: ['db1$ns$t', 'db1$ns$u'] },
	'GET /v1/namespace/db1/list': { namespaces: ['ns'] },
	'GET /v1/namespace/db1%24ns/table/list': { tables: ['t', 'u'] },
	'GET /management/v1/warehouses/db1': warehouse('db1'),
	'GET /management/v1/warehouses/db1/trash': { objects: [] },
	[`GET /management/v1/table/${NESTED}/tasks`]: { trash: [] },
	[`POST /v1/table/${NESTED}/drop`]: { transaction_id: `db1$ns$t$${DROPPED.uuid}` },
});

const DROPPED = {
	kind: 'table',
	id: 'db1$ns$t',
	uuid: '7c1d2e3f-0000-4000-8000-000000000076',
	location: 's3://lance-catalog/db1$ns$t',
	dropped_by: 'e2e',
	dropped_at: '2023-12-23T14:00:00Z',
	expires_at: '2099-12-30T14:00:00Z',
};

/** The same once `t` is dropped. */
const droppedRoutes = (): Record<string, unknown> => ({
	'GET /management/v1/tables': { tables: ['db1$ns$u'] },
	'GET /v1/namespace/db1%24ns/table/list': { tables: ['u'] },
	'GET /management/v1/warehouses/db1/trash': { objects: [DROPPED] },
	[`GET /management/v1/table/${NESTED}/tasks`]: { trash: [DROPPED] },
	[`POST /v1/table/${NESTED}/describe`]: { status: 404, body: { detail: 'Table not found' } },
});

/** Has the catalog's answers change with the write that `path` sends. */
async function thenAnswer(
	page: Page,
	path: string,
	routes: Record<string, unknown>,
): Promise<void> {
	await page.route(`**/api/catalog${path}*`, async (route) => {
		await seed(page, routes);
		await route.continue();
	});
}

const treeRow = (page: Page, name: string): Locator =>
	page
		.getByRole('tree', { name: 'Warehouses of acme' })
		.getByRole('treeitem', { name, exact: true });

/** Types the table's name in the dialog that is open, and presses its button. */
async function confirmDanger(page: Page, action: 'Drop table' | 'Deregister'): Promise<void> {
	const dialog = page.getByRole('alertdialog');
	await dialog.getByLabel('Type t to confirm').fill('t');
	await dialog.getByRole('button', { name: action, exact: true }).click();
}

test('a drop waits for the table’s name, typed, and leaves its reader in the namespace, which lists it as dropped', async ({
	page,
}) => {
	await seed(page, nestedRoutes());
	await thenAnswer(page, `/v1/table/${NESTED}/drop`, droppedRoutes());
	await page.goto('/projects/acme/tables');
	await page.getByRole('main').getByRole('link', { name: 't', exact: true }).click();
	await expect(treeRow(page, 't')).toHaveAttribute('aria-current', 'page');
	const danger = await openSetting(page, 'Rename, protect or drop');
	await danger.getByRole('button', { name: 'Drop table' }).click();
	const dialog = page.getByRole('alertdialog', { name: 'Drop table t' });
	await expect(dialog).toContainText('This drops db1 › ns › t with every version, tag and branch.');
	await expect(dialog).toContainText(/It can be restored for 7 days, until .+\. After that/);
	await expect(dialog.getByRole('button', { name: 'Drop table' })).toBeDisabled();
	expect(await callTo(page, `/v1/table/${NESTED}/drop`)).toBeUndefined();
	await confirmDanger(page, 'Drop table');

	await expect(page).toHaveURL(/\/projects\/acme\/namespaces\/db1%24ns$/);
	// A dialog left open could send the drop a second time.
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	await expect(toast(page)).toContainText('Dropped db1 › ns › t');
	await expect(toast(page)).toContainText('It can be restored until 30 Dec 2099, 14:00.');
	const trash = page.getByRole('table', { name: 'Dropped from this namespace' });
	await expect(trash.getByRole('cell', { name: 't', exact: true })).toBeVisible();
	await expect(treeRow(page, 'u')).toBeVisible();
	await expect(treeRow(page, 't')).toHaveCount(0);
	// Back opens the page before the dropped table's own.
	await page.goBack();
	await expect(page).toHaveURL(/\/projects\/acme\/tables$/);
	await expect(page.getByRole('main').getByRole('link', { name: 't', exact: true })).toHaveCount(0);
});

// The message with the Undo stays while its reader moves on, so each page that lists the table takes it back.
for (const { on, goThere } of [
	{ on: 'the page of its namespace', goThere: async () => {} },
	{ on: 'the Tables list', goThere: async (page: Page) => void (await page.goBack()) },
]) {
	test(`Undo on ${on} restores the dropped table, which is listed there and in the tree again`, async ({
		page,
	}) => {
		await seed(page, nestedRoutes());
		await thenAnswer(page, `/v1/table/${NESTED}/drop`, droppedRoutes());
		const undrop = `/management/v1/table/${NESTED}/undrop`;
		await seed(page, { [`POST ${undrop}`]: { location: DROPPED.location } });
		await thenAnswer(page, undrop, nestedRoutes());
		await page.goto('/projects/acme/tables');
		const listed = page.getByRole('main').getByRole('link', { name: 't', exact: true });
		await listed.click();
		const danger = await openSetting(page, 'Rename, protect or drop');
		await danger.getByRole('button', { name: 'Drop table' }).click();
		await confirmDanger(page, 'Drop table');
		const trash = page.getByRole('table', { name: 'Dropped from this namespace' });
		await expect(trash).toBeVisible();
		await goThere(page);
		await expect(
			page.getByRole('main').getByRole('link', { name: 'u', exact: true }),
		).toBeVisible();
		await expect(listed).toHaveCount(0);

		await toast(page).getByRole('button', { name: 'Undo' }).click();
		const restored = toast(page).filter({ hasText: 'Restored db1 › ns › t' });
		await expect(restored).toBeVisible();
		// Several tables of the name may have been dropped.
		expect(await callTo(page, `${undrop}?uuid=${DROPPED.uuid}`)).toBeDefined();
		await expect(listed).toBeVisible();
		await expect(trash).toHaveCount(0);
		await expect(treeRow(page, 't')).toBeVisible();
		await restored.getByRole('button', { name: 'Open' }).click();
		await expect(page.getByRole('heading', { name: 'db1 › ns › t' })).toBeVisible();
		await expect(page.getByRole('heading', { name: 'Schema' })).toBeVisible();
	});
}

test('a drop for good offers no Undo, though an older table of its name can still be restored', async ({
	page,
}) => {
	await seed(page, {
		...nestedRoutes(),
		[`POST /v1/table/${NESTED}/drop`]: {
			transaction_id: 'db1$ns$t$0f0e0d0c-0000-4000-8000-000000000077',
		},
	});
	// The trash holds the older one alone.
	await thenAnswer(page, `/v1/table/${NESTED}/drop`, droppedRoutes());
	await page.goto(`/projects/acme/tables/${NESTED}`);
	const danger = await openSetting(page, 'Rename, protect or drop');
	await danger.getByRole('button', { name: 'Drop table' }).click();
	await confirmDanger(page, 'Drop table');
	await expect(toast(page)).toHaveText('Dropped db1 › ns › t');
});

test('a drop keeps its question open until it is answered, and leaves a reader who went elsewhere where they are', async ({
	page,
}) => {
	await seed(page, nestedRoutes());
	let answer = (): void => {};
	const held = new Promise<void>((resolve) => (answer = resolve));
	await page.route(`**/api/catalog/v1/table/${NESTED}/drop`, async (route) => {
		await held;
		await seed(page, droppedRoutes());
		await route.continue();
	});
	await page.goto('/projects/acme/tables');
	await page.getByRole('main').getByRole('link', { name: 't', exact: true }).click();
	const danger = await openSetting(page, 'Rename, protect or drop');
	await danger.getByRole('button', { name: 'Drop table' }).click();
	await confirmDanger(page, 'Drop table');
	await page.keyboard.press('Escape');
	await expect(page.getByRole('alertdialog', { name: 'Drop table t' })).toHaveAttribute(
		'data-state',
		'open',
	);

	await page.goBack();
	await page.getByRole('main').getByRole('link', { name: 'u', exact: true }).click();
	await expect(page).toHaveURL(/\/tables\/db1%24ns%24u$/);
	answer();
	await expect(toast(page)).toContainText('Dropped db1 › ns › t');
	await expect(page).toHaveURL(/\/tables\/db1%24ns%24u$/);
});

test('a drop that is not confirmed says so, and the lists beside it are read again', async ({
	page,
}) => {
	await seed(page, nestedRoutes());
	await page.route(`**/api/catalog/v1/table/${NESTED}/drop`, async (route) => {
		await seed(page, droppedRoutes());
		await json(route, { detail: 'Service Unavailable' }, 503);
	});
	await page.goto(`/projects/acme/tables/${NESTED}`);
	const inTree = page.getByRole('treeitem', { name: 't', exact: true, includeHidden: true });
	await expect(inTree).toHaveCount(1);
	const danger = await openSetting(page, 'Rename, protect or drop');
	await danger.getByRole('button', { name: 'Drop table' }).click();
	await confirmDanger(page, 'Drop table');
	await expect(page.getByRole('alertdialog').getByRole('alert')).toHaveText(
		'Not confirmed: the catalog failed (HTTP 503), so it may have been dropped. Reload to see.',
	);
	await expect(inTree).toHaveCount(0);
});

test('deregister confirms in its own words, once the table’s name is typed', async ({ page }) => {
	await seed(page, nestedRoutes());
	await page.goto(`/projects/acme/tables/${NESTED}`);
	const danger = await openSetting(page, 'Rename, protect or drop');
	await danger.getByRole('button', { name: 'Deregister' }).click();
	const dialog = page.getByRole('alertdialog', { name: 'Deregister table t' });
	await expect(dialog).toContainText('Its data stays where it is');
	await confirmDanger(page, 'Deregister');
	await expect(page).toHaveURL(/\/projects\/acme\/namespaces\/db1%24ns$/);
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	await expect(toast(page)).toContainText('Deregistered db1 › ns › t');
	expect(await callTo(page, `/v1/table/${NESTED}/deregister`)).toBeDefined();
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
		'You may not drop this table: only a modifier or an owner of it may.',
	);
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/db1%24t$/);
});

test('a person renames a table and lands on its page under the new name', async ({ page }) => {
	await seed(page, RENAMED_ROUTES);
	await page.goto('/projects/acme/tables');
	await page.getByRole('link', { name: 't', exact: true }).click();
	const danger = await openSetting(page, 'Rename, protect or drop');
	await danger.getByLabel('Rename table to').fill('t2');
	await danger.getByRole('button', { name: 'Rename' }).click();
	// No namespace in the body: the table keeps its own.
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/rename`))
		.toEqual({ new_table_name: 't2' });
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/db1%24t2$/);
	await expect(page.getByRole('heading', { name: 'db1 › t2' })).toBeVisible();
	// Back does not open the old name.
	await page.goBack();
	await expect(page).toHaveURL(/\/projects\/acme\/tables$/);
});

test('a rename to a name already taken says so and stays on the page', async ({ page }) => {
	await seed(page, {
		[`POST /v1/table/${TABLE}/rename`]: {
			status: 409,
			body: { code: 5, detail: 'table already exists: db1.other' },
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	const danger = await openSetting(page, 'Rename, protect or drop');
	await danger.getByLabel('Rename table to').fill('other');
	await danger.getByRole('button', { name: 'Rename' }).click();
	await expect(danger.getByRole('alert')).toHaveText(
		'Its namespace already has a table of that name.',
	);
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/db1%24t$/);
	await expect(page.getByRole('heading', { name: 'db1 › t' })).toBeVisible();
});

/** The name of the switch in the panel that renames, protects and drops. */
const PROTECTED = 'Protected';

test('a person protects a table, which then offers no drop and says why', async ({ page }) => {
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
	const toggle = danger.getByRole('switch', { name: PROTECTED });
	const drop = danger.getByRole('button', { name: 'Drop table' });
	await expect(toggle).not.toBeChecked();
	await expect(drop).toBeEnabled();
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
	for (const name of ['Rename', 'Deregister', 'Drop table']) {
		const button = danger.getByRole('button', { name });
		await expect(button).toBeDisabled();
		await expect(button).toHaveAccessibleDescription(
			'The table is protected. Clear its protection first.',
		);
	}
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
	const toggle = danger.getByRole('switch', { name: PROTECTED });
	await expect(toggle).toBeChecked();
	await expect(danger.getByTestId('table-protection')).toContainText('e2e protected it.');
	await toggle.click();
	const confirm = page.getByRole('alertdialog', { name: 'Clear the protection of t' });
	await expect(confirm.getByRole('button', { name: 'Clear protection' })).toBeDisabled();
	expect(await protectionPosts(page)).toEqual([]);
	await confirm.getByLabel(/Type .* to confirm/).fill('t');
	await confirm.getByRole('button', { name: 'Clear protection' }).click();
	await expect.poll(() => protectionPosts(page)).toEqual([{ protected: false }]);
	await expect(confirm).toBeHidden();
	await expect(toggle).not.toBeChecked();
	await expect(danger.getByRole('button', { name: 'Drop table' })).toBeEnabled();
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
	const toggle = danger.getByRole('switch', { name: PROTECTED });
	await toggle.click();
	const confirm = page.getByRole('alertdialog');
	await confirm.getByLabel(/Type .* to confirm/).fill('t');
	await confirm.getByRole('button', { name: 'Clear protection' }).click();
	await expect(confirm.getByRole('alert')).toHaveText(
		'You may not change this table’s protection: only a modifier or an owner of it may.',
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
	const toggle = danger.getByRole('switch', { name: PROTECTED });
	await toggle.click();
	await expect(danger.getByRole('alert')).toContainText(
		'You may not change this table’s protection',
	);
	await expect(toggle).not.toBeChecked();
});

test('a person reads how many rows a filter matches, updates them, and reads how many changed', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Update or delete rows');
	const filter = section.getByLabel('Row filter');
	await expect(filter).toHaveAccessibleDescription('No filter: an update changes every row.');
	await filter.fill('id > 3');
	await expect(filter).toHaveAccessibleDescription('This matches 2 of 5 rows.');
	await section.getByLabel('Column 1', { exact: true }).fill('name');
	await section.getByLabel('New value 1').fill("'x'");
	await section.getByRole('button', { name: 'Update rows' }).click();
	// Each update is a pair of column and SQL expression.
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/update`))
		.toEqual({ predicate: 'id > 3', updates: [['name', "'x'"]] });
	await expect(section).toContainText(
		'Updated 2 rows. That is v4, and the version before it can be restored, on Versions.',
	);
});

test('a filter shows no count of another filter, and says why it cannot be counted', async ({
	page,
}) => {
	const counts = `**/v1/table/${TABLE}/count_rows`;
	await page.goto('/projects/acme/tables/db1%24t');
	const section = await openSetting(page, 'Update or delete rows');
	const filter = section.getByLabel('Row filter');
	await filter.fill('id > 3');
	await expect(filter).toHaveAccessibleDescription('This matches 2 of 5 rows.');

	let answer = (): void => {};
	const held = new Promise<void>((resolve) => (answer = resolve));
	await page.route(counts, async (route) => {
		await held;
		await json(route, { detail: "the table has no column 'nope'" }, 404);
	});
	await filter.fill('nope > 3');
	await expect(filter).toHaveAccessibleDescription('Counting the rows it matches…');
	answer();
	await expect(filter).toHaveAccessibleDescription(
		"The catalog cannot read this filter: the table has no column 'nope'.",
	);

	await page.unroute(counts);
	await page.route(counts, (route) => json(route, { detail: 'Service Unavailable' }, 503));
	await filter.fill('id > 4');
	await expect(filter).toHaveAccessibleDescription(
		'The rows it matches could not be counted: the catalog is unavailable (HTTP 503).',
	);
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
	await section.getByRole('button', { name: 'Add a column' }).click();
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
	await expect(confirm).toContainText('Every row matching id = 9 (now 2 of 5) is deleted');
	await expect(confirm.getByRole('button', { name: 'Delete rows' })).toBeDisabled();
	await confirm.getByLabel(/Type .* to confirm/).fill('t');
	await seed(page, { [`POST /v1/table/${TABLE}/count_rows`]: { status: 200, body: 0 } });
	await confirm.getByRole('button', { name: 'Delete rows' }).click();
	await expect
		.poll(() => bodyOf(page, `/v1/table/${TABLE}/delete`))
		.toEqual({ predicate: 'id = 9' });
	// The answer to a delete has no row count.
	await expect(section).toContainText(
		'Deleted the rows where id = 9. That is v5, and the version before it can be restored, on Versions.',
	);
	await expect(section.getByLabel('Row filter')).toHaveAccessibleDescription(
		'This matches 0 of 0 rows.',
	);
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
	await expect(page.getByRole('tab')).toHaveText([/overview/i, /connect/i, /access/i]);
	await expect(page.getByTestId('read-failed')).toHaveCount(0);
	await expect(page.getByRole('button', { name: 'Add column' })).toHaveCount(0);
	expect(sent).toEqual(['/v1/table/db1%24fresh/describe']);
	await state.getByLabel('First rows, as a JSON array of objects').fill('[{"id": 1}]');
	await state.getByRole('button', { name: 'Write first rows' }).click();
	await expect.poll(() => created).toEqual(['POST']);

	await page.getByRole('tab', { name: 'connect' }).click();
	await expect(state).toBeHidden();
	await expect(page.locator('#main-content')).toContainText('table_id=["db1", "fresh"]');
	await page.getByRole('tab', { name: 'access' }).click();
	await expect(page.getByTestId('access-grants')).toBeVisible();
});

const GONE = 'db1%24dropped';
const TRASH_ENTRY = {
	kind: 'table',
	id: 'db1$dropped',
	uuid: '7c1d2e3f-0000-4000-8000-000000000075',
	location: 's3://lance-catalog/db1$dropped',
	dropped_by: 'dex~08a8684b-db88-4b73-90a9-3cd1661f5431',
	dropped_at: '2023-08-01T09:15:00Z',
	expires_at: '2099-08-08T09:15:00Z',
};

/** An earlier table of the same name, dropped too. */
const EARLIER_ENTRY = {
	...TRASH_ENTRY,
	uuid: '7c1d2e3f-0000-4000-8000-000000000074',
	dropped_at: '2023-07-30T09:15:00Z',
	expires_at: '2099-08-06T09:15:00Z',
};

const notRegistered: Record<string, unknown> = {
	[`POST /v1/table/${GONE}/describe`]: { status: 404, body: { detail: 'Table not found' } },
};

/** A dropped table that can still be restored. */
const inTheTrash = (): Record<string, unknown> => ({
	...notRegistered,
	[`GET /management/v1/table/${GONE}/tasks`]: { trash: [EARLIER_ENTRY, TRASH_ENTRY] },
});

test('a dropped table’s page says who dropped it and until when it can be restored, and offers that only in time', async ({
	page,
}) => {
	await seed(page, inTheTrash());
	await page.goto(`/projects/acme/tables/${GONE}`);

	const dropped = page.getByTestId('dropped-table');
	await expect(dropped.getByRole('heading')).toContainText(
		'This table was dropped, and can be restored until 8 Aug 2099, 09:15',
	);
	// The catalog knows no name for this principal, so its key is shown.
	await expect(dropped).toContainText(`${TRASH_ENTRY.dropped_by} dropped it on 1 Aug 2023, 09:15.`);
	await expect(
		dropped.getByRole('button', { name: `Copy ${TRASH_ENTRY.dropped_by}` }),
	).toBeVisible();
	await expect(dropped.getByRole('button', { name: 'Restore this table' })).toBeVisible();

	// The catalog refuses a restore past the deadline.
	await seed(page, {
		[`GET /management/v1/table/${GONE}/tasks`]: {
			trash: [{ ...TRASH_ENTRY, expires_at: '2023-08-08T09:15:00Z', expired: true }],
		},
	});
	await page.reload();
	await expect(dropped.getByRole('heading')).toHaveText(
		'This table was dropped, and it is too late to restore it',
	);
	await expect(dropped).toContainText('It could be restored until 8 Aug 2023, 09:15.');
	await expect(page.getByRole('button', { name: 'Restore this table' })).toHaveCount(0);
});

test('a trash record that could not be read is said to be unread, not that the table is gone', async ({
	page,
}) => {
	// Only a 404 means that nothing can be restored. After any other failure the table may still be in the trash.
	await seed(page, {
		...notRegistered,
		[`GET /management/v1/table/${GONE}/tasks`]: { status: 403, body: { detail: 'Forbidden' } },
	});
	await page.goto(`/projects/acme/tables/${GONE}`);

	const unread = page.getByTestId('read-failed');
	await expect(unread).toContainText(
		'The catalog does not know this table. Whether its trash holds it could not be read: the catalog refused it (HTTP 403).',
	);
	await expect(page.getByTestId('table-not-visible')).toHaveCount(0);

	// What was refused is not asked for again by itself.
	await seed(page, inTheTrash());
	await unread.getByRole('button', { name: 'Try again' }).click();
	await expect(page.getByTestId('dropped-table')).toBeVisible();
	await expect(unread).toHaveCount(0);
});

test('a person restores a dropped table from its page, and it opens again', async ({ page }) => {
	const undrop = `/management/v1/table/${GONE}/undrop`;
	await seed(page, { ...inTheTrash(), [`POST ${undrop}`]: { location: TRASH_ENTRY.location } });
	await thenAnswer(page, undrop, {
		[`POST /v1/table/${GONE}/describe`]: { ...DESCRIBE, location: TRASH_ENTRY.location },
	});
	await page.goto(`/projects/acme/tables/${GONE}`);
	await page.getByRole('button', { name: 'Restore this table' }).click();
	await expect(page.getByRole('heading', { name: 'Schema' })).toBeVisible();
	await expect(page.getByTestId('dropped-table')).toHaveCount(0);
	await expect(toast(page)).toContainText('Restored db1 › dropped');
	// The newest drop of the name.
	expect(await callTo(page, `${undrop}?uuid=${TRASH_ENTRY.uuid}`)).toBeDefined();
});

test('a refused restore says why, and can be tried again', async ({ page }) => {
	await seed(page, {
		...inTheTrash(),
		[`POST /management/v1/table/${GONE}/undrop`]: {
			status: 403,
			body: { detail: 'can_drop required on table:db1$dropped' },
		},
	});
	await page.goto(`/projects/acme/tables/${GONE}`);
	const restore = page.getByRole('button', { name: 'Restore this table' });
	await restore.click();
	await expect(page.getByTestId('undrop-problem')).toHaveText(
		'You may not restore this table: only a modifier or an owner of it may.',
	);
	await expect(restore).toBeEnabled();
});

test('a restore that nothing confirms says so over what was read before, which is read again on asking', async ({
	page,
}) => {
	await page.clock.install();
	await seed(page, inTheTrash());
	await page.goto(`/projects/acme/tables/${GONE}`);
	const restore = page.getByRole('button', { name: 'Restore this table' });
	await expect(restore).toBeVisible();
	// The page would read it again by itself too.
	await page.clock.pauseAt(Date.now() + 10_000);
	await catalogDown(page);
	await restore.click();
	const outOfDate = page.getByTestId('out-of-date');
	await expect(outOfDate).toContainText('what you see may be out of date');
	await expect(page.getByTestId('undrop-problem')).toHaveText(
		'Not confirmed: the catalog failed (HTTP 503), so it may have been restored. Reload to see.',
	);

	await catalogUp(page);
	await seed(page, { [`POST /v1/table/${GONE}/describe`]: DESCRIBE });
	await outOfDate.getByRole('button', { name: 'Try again' }).click();
	await expect(page.getByRole('heading', { name: 'Schema' })).toBeVisible();
	await expect(outOfDate).toHaveCount(0);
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
	await expect(page.getByTestId('dropped-table')).toHaveCount(0);
	await expect(page.getByTestId('read-failed')).toHaveCount(0);
});

test('a classified column is marked in the schema, and Connect says so and reads the rows through the catalog', async ({
	page,
}) => {
	const field = (name: string, type: unknown, metadata = {}) => ({
		name,
		type,
		nullable: true,
		metadata,
	});
	const ssn = field('ssn', { type: 'utf8' }, { 'rask.classification': 'pii' });
	const fields = [
		field('id', { type: 'int64' }),
		field('person', { type: 'struct', fields: [ssn] }),
	];
	await seed(page, {
		[`POST /v1/table/${TABLE}/describe`]: { ...DESCRIBE, schema: { fields } },
	});
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('button', { name: 'Fields of person' }).click();
	const schema = page.getByRole('region', { name: 'Schema' });
	await expect(schema.locator('tbody tr').nth(2)).toHaveText(/ssn\s*Classified as pii\s*utf8/);

	await page.getByRole('tab', { name: 'connect' }).click();
	const connect = page.getByTestId('connect');
	await expect(connect).toContainText('because its column person.ssn is classified.');
	await expect(connect.getByTestId('connect-python')).toContainText('table = ["db1", "t"]');
	await expect(connect.getByTestId('connect-python')).toContainText('catalog.query_table(');
	// The catalog gives no key for such a table, so code that opens its files would fail.
	await expect(connect).not.toContainText('lance.dataset(');
	await expect(connect).not.toContainText('open_table(');
});

test('Connect copies the reader’s own token, says what it carries and when it ends, and shows it nowhere', async ({
	context,
	page,
}) => {
	await context.grantPermissions(['clipboard-read', 'clipboard-write']);
	await page.goto('/projects/acme/tables/db1%24t?tab=connect');
	const connect = page.getByTestId('connect');
	await expect(connect.getByTestId('token-terms')).toHaveText(
		// The year stands there in the last hour of one.
		/It carries all your rights in rask and works until \d{1,2} [A-Z][a-z]{2}( \d{4})?, \d{2}:\d{2}, for whoever/,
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
