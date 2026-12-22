import { expect, test, type Page, type Route } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { tableStats } from '../table-stats';

// A table's commit log on the Versions tab. The history is answered with `page.route`, everything else by the mock catalog.

const json = (route: Route, body: unknown, status = 200) =>
	route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

type Body = Record<string, unknown>;

const TABLE = 'db1%24t';

const ALICE = 'dex~alice';
const MAINTENANCE = 'kubernetes~system:serviceaccount:rask:rask-maintenance';

/** An answer in the form pylance's operations give it: a field that an operation does not have is absent, and
 *  `fields_modified` is 0 even for an update that changed a column. The time of version 1 has no offset. */
const HISTORY = {
	table: 'db1$t',
	versions: [
		{
			version: 5,
			timestamp: '2023-11-14T22:20:00+00:00',
			operation: 'CreateIndex',
			schema_set: false,
			author: MAINTENANCE,
		},
		{
			version: 4,
			timestamp: '2023-11-14T22:18:20+00:00',
			operation: 'Update',
			update_mode: 'rewrite_rows',
			fields_modified: 0,
			updated_fragments: 1,
			new_fragments: 1,
			removed_fragment_ids: 0,
			schema_set: false,
			author: ALICE,
			job: 'clean-orders',
			job_namespace: 'pipelines',
			run_id: '0198c3a1-0000-7000-8000-000000000001',
		},
		{
			version: 3,
			timestamp: '2023-11-14T22:16:40+00:00',
			operation: 'Delete',
			predicate: 'id = 2',
			updated_fragments: 1,
			deleted_fragment_ids: 0,
			schema_set: false,
		},
		{
			version: 2,
			timestamp: '2023-11-14T22:15:00+00:00',
			operation: 'Append',
			fragments: 1,
			schema_set: false,
		},
		{
			version: 1,
			timestamp: '2026-07-26T16:18:04.026416',
			operation: 'Overwrite',
			fragments: 1,
			schema_set: true,
		},
	],
};

const DETAIL_ROUTES: Record<string, unknown> = {
	[`POST /v1/table/${TABLE}/describe`]: {
		version: 5,
		location: 's3://lance-catalog/db1$t',
		schema: { fields: [{ name: 'id', type: { type: 'int64' }, nullable: false }] },
		metadata: {},
	},
	[`POST /v1/table/${TABLE}/stats`]: tableStats(3, 2048, 1),
	[`POST /v1/table/${TABLE}/tags/list`]: { tags: { blessed: { version: 3, manifestSize: 512 } } },
	[`POST /v1/table/${TABLE}/branches/list`]: {
		branches: { main: { createAt: 1_700_000_000, manifestSize: 512, parentVersion: 0 } },
	},
	[`POST /v1/table/${TABLE}/index/list`]: { indexes: [] },
	[`POST /management/v1/table/${TABLE}/policy/describe`]: {
		kind: 'table',
		id: decodeURIComponent(TABLE),
		set: false,
	},
	[`POST /v1/table/${TABLE}/restore`]: {},
};

let token: string;
let historyStatus: number;
let historyBody: unknown;
let historyCalls: string[];
/** The status for the read of the newest version that a restore makes first. */
let tipStatus: number;
let olderBody: unknown;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

const calls = async (page: Page): Promise<Body[]> => {
	const res = await page.request.get(`${MOCK_CATALOG}/__mock/calls`, {
		headers: { authorization: `Bearer ${token}` },
	});
	return ((await res.json()) as { calls: Body[] }).calls;
};

const restoreCall = async (page: Page): Promise<Body | undefined> =>
	(await calls(page)).find((c) => c.path === `/v1/table/${TABLE}/restore`);

async function stub(page: Page): Promise<void> {
	await page.route('**/api/catalog/management/v1/table/*/history*', (route) => {
		historyCalls.push(new URL(route.request().url()).search);
		const search = new URL(route.request().url()).searchParams;
		if (search.get('limit') === '1' && tipStatus !== 200)
			return json(route, { detail: 'Not Found' }, tipStatus);
		if (search.get('page_token') !== null) return json(route, olderBody);
		return historyStatus === 200
			? json(route, historyBody)
			: json(route, { detail: 'Not Found' }, historyStatus);
	});
}

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	historyStatus = 200;
	historyBody = HISTORY;
	historyCalls = [];
	tipStatus = 200;
	olderBody = { table: 'db1$t', versions: [] };
	await signIn(context, { token });
	await mockMe(page);
	await stub(page);
	await seed(page, DETAIL_ROUTES);
});

async function openLog(page: Page): Promise<void> {
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'versions' }).click();
	await expect(page.getByRole('region', { name: 'Commit log' })).toBeVisible();
}

const rowFor = (page: Page, version: number) =>
	page
		.getByTestId('commit-log')
		.locator('tbody tr')
		.filter({ hasText: `v${version}` })
		.first();

test('the commit log lists the newest version first, each under Lance’s name for its operation', async ({
	page,
}) => {
	await openLog(page);
	const rows = page.getByTestId('commit-log').locator('tbody tr');
	await expect(rows.first()).toContainText('v5');
	await expect(rows.first()).toContainText('CreateIndex');
	await expect(rowFor(page, 2)).toContainText('Append');
	await expect(rowFor(page, 1)).toContainText('Overwrite');
});

test('a delete shows which rows it removed, by its filter', async ({ page }) => {
	await openLog(page);
	await expect(rowFor(page, 3)).toContainText('where id = 2');
});

test('a restore says which version it brought back', async ({ page }) => {
	const restore = {
		version: 6,
		timestamp: '2023-11-14T22:21:40+00:00',
		operation: 'Restore',
		restored_from: 2,
		schema_set: false,
	};
	historyBody = { ...HISTORY, versions: [restore, ...HISTORY.versions] };
	await openLog(page);
	await expect(rowFor(page, 6)).toContainText('restored v2');
});

test('an update never claims that it rewrote 0 fields', async ({ page }) => {
	await openLog(page);
	const row = rowFor(page, 4);
	await expect(row).toContainText('rewrite_rows');
	await expect(row).toContainText('+1 fragment');
	// pylance reports 0 for an update that changed a column, so "0 fields" would be false.
	await expect(row).not.toContainText('0 field');
	await expect(row).not.toContainText('-0 fragment');
});

test('the when column reads an aware time with its offset, as every page does, and never reinterprets one without', async ({
	page,
}) => {
	await openLog(page);
	await expect(rowFor(page, 5)).toContainText(
		/2023-11-1[45] \d{2}:\d{2}:\d{2} UTC([+-]\d{2}:\d{2})?/,
	);
	// `new Date()` would read a time without an offset in the browser's zone, so it is shown as it was received.
	await expect(rowFor(page, 1)).toContainText('2026-07-26T16:18:04.026416');
	await page.getByRole('button', { name: 'Details of v1', exact: true }).click();
	await expect(page.getByTestId('commit-panel')).toContainText('with no offset');
});

test('a person can narrow the log to one operation, or to the versions that set the columns', async ({
	page,
}) => {
	await openLog(page);
	await expect(page.getByTestId('commit-log').locator('tbody tr')).toHaveCount(5);
	const filters = page.getByRole('group', { name: 'Filter by operation' });
	await filters.getByRole('button', { name: /Delete/ }).click();
	await expect(filters.getByRole('button', { name: /Delete/ })).toHaveAttribute(
		'aria-pressed',
		'true',
	);
	await expect(page.getByTestId('commit-log').locator('tbody tr')).toHaveCount(1);
	await expect(page.getByTestId('commit-log').locator('tbody tr').first()).toContainText(
		'where id = 2',
	);
	// The second click turns the filter off.
	await filters.getByRole('button', { name: /Delete/ }).click();
	await expect(page.getByTestId('commit-log').locator('tbody tr')).toHaveCount(5);
	await page.getByLabel('Schema changes only').check();
	// Only version 1 set the schema.
	await expect(page.getByTestId('commit-log').locator('tbody tr')).toHaveCount(1);
	await expect(page.getByTestId('commit-log').locator('tbody tr').first()).toContainText('v1');
});

test('a commit’s details show every field Lance recorded', async ({ page }) => {
	await openLog(page);
	await page.getByRole('button', { name: 'Details of v4', exact: true }).click();
	const panel = page.getByTestId('commit-panel');
	// The panel lists every field of the answer, including those that the row leaves out.
	await expect(panel).toContainText('fields_modified');
	await expect(panel).toContainText('update_mode');
	await expect(panel).toContainText('rewrite_rows');
});

test('a log the catalog does not find lists no version, and says so', async ({ page }) => {
	historyStatus = 404;
	await openLog(page);
	const section = page.getByRole('region', { name: 'Commit log' });
	await expect(section.getByRole('status')).toContainText('was not found');
	await expect(section).toContainText('No versions');
});

test('a reader who may not read the log is told so, not that it was not found', async ({
	page,
}) => {
	historyStatus = 403;
	await openLog(page);
	await expect(page.getByRole('region', { name: 'Commit log' }).getByRole('status')).toContainText(
		'You may not read this table’s commit log',
	);
	await expect(page.getByRole('region', { name: 'Commit log' })).not.toContainText('was not found');
});

test('a log answer the console cannot read is reported', async ({ page }) => {
	// `version` must be a number.
	historyBody = { table: 'db1$t', versions: [{ version: 'five', operation: 'Append' }] };
	await openLog(page);
	await expect(page.getByRole('region', { name: 'Commit log' }).getByRole('status')).toContainText(
		'drifted from the contract',
	);
});

test('a restore is refused when someone committed since the page was read', async ({ page }) => {
	await openLog(page);
	await page.getByRole('button', { name: 'Details of v2', exact: true }).click();
	await page.getByTestId('commit-panel').getByRole('button', { name: 'Restore v2' }).click();
	const dialog = page.getByRole('alertdialog', { name: 'Restore version 2' });
	// Someone else commits version 6 while the page is open.
	historyBody = { table: 'db1$t', versions: [{ version: 6, operation: 'Append' }] };
	await dialog.getByLabel('Type v2 to confirm').fill('v2');
	await dialog.getByRole('button', { name: 'Restore' }).click();
	await expect(dialog.getByRole('alert')).toContainText('moved to v6');
	expect(await restoreCall(page)).toBeUndefined();
});

test('restore says so when the staleness check could not run', async ({ page }) => {
	tipStatus = 404;
	await openLog(page);
	await page.getByRole('button', { name: 'Details of v2', exact: true }).click();
	await page.getByTestId('commit-panel').getByRole('button', { name: 'Restore v2' }).click();
	const dialog = page.getByRole('alertdialog', { name: 'Restore version 2' });
	await dialog.getByLabel('Type v2 to confirm').fill('v2');
	await dialog.getByRole('button', { name: 'Restore' }).click();
	await expect.poll(async () => (await restoreCall(page))?.body).toEqual({ version: 2 });
	await expect(page.getByRole('region', { name: 'Commit log' })).toContainText(
		'concurrent-write check could not run',
	);
});

test('older commits load on asking, from the page token the log answered', async ({ page }) => {
	historyBody = { ...HISTORY, versions: HISTORY.versions.slice(0, 3), page_token: 'below-v3' };
	olderBody = { table: 'db1$t', versions: HISTORY.versions.slice(3) };
	await openLog(page);
	await expect(page.getByTestId('commit-log').locator('tbody tr')).toHaveCount(3);
	await expect.poll(() => historyCalls).toEqual(['?limit=50']);
	await page.getByRole('button', { name: 'Load 50 older commits' }).click();
	await expect(page.getByTestId('commit-log').locator('tbody tr')).toHaveCount(5);
	await expect(rowFor(page, 1)).toContainText('Overwrite');
	expect(historyCalls).toContain('?limit=50&page_token=below-v3');
	await expect(page.getByRole('button', { name: /older commits/ })).toHaveCount(0);
});

test('the Versions tab opens from its address', async ({ page }) => {
	await openLog(page);
	await expect(page).toHaveURL(/\?tab=versions/);
	await page.reload();
	await expect(page.getByRole('tab', { name: 'versions' })).toHaveAttribute(
		'aria-selected',
		'true',
		{
			timeout: 20_000,
		},
	);
	await expect(page.getByRole('region', { name: 'Commit log' })).toBeVisible({ timeout: 20_000 });
});

/** The run that wrote version 4. One input no longer exists, and `complete: false` says that another was left out. */
const RUN_V4 = {
	table: 'db1$t',
	uuid: 'u-t',
	version: 4,
	operation: 'Update',
	author: 'user:alice@example.org',
	job: 'clean-orders',
	job_namespace: 'pipelines',
	run_id: '0198c3a1-run',
	committed_at: '2026-12-01T10:00:00Z',
	inputs: [
		{ uuid: 'u-src', name: 'db1$src', standing: true, version: 7 },
		{ uuid: 'u-old', name: 'db1$old', standing: false, version: 2, branch: 'exp' },
	],
	complete: false,
};

test('a version’s run names its author, job, run and the inputs it read; a version with no recorded run says so', async ({
	page,
}) => {
	await seed(page, { [`GET /management/v1/table/${TABLE}/provenance?version=4`]: RUN_V4 });
	await page.request.post(`${MOCK_CATALOG}/__mock/names`, {
		data: { bearer: token, names: { [ALICE]: { display_name: 'Alice Ek', email: null } } },
	});
	const provenance: string[] = [];
	page.on('request', (req) => {
		const url = new URL(req.url());
		if (url.pathname.endsWith('/provenance')) provenance.push(url.search);
	});
	await openLog(page);
	const v4Author = rowFor(page, 4).getByTestId('commit-author');
	await expect(v4Author).toContainText('Alice Ek');
	await expect(v4Author.getByRole('button', { name: `Copy ${ALICE}` })).toBeVisible();
	const v5Author = rowFor(page, 5).getByTestId('commit-author');
	await expect(v5Author).toContainText('rask-maintenance');
	await expect(v5Author.getByRole('button', { name: `Copy ${MAINTENANCE}` })).toBeVisible();
	await expect(rowFor(page, 3).getByTestId('commit-author')).toHaveText('—');
	await expect(rowFor(page, 4).getByTestId('run-job')).toHaveText('clean-orders');
	await expect(rowFor(page, 5).getByTestId('run-job')).toHaveText('—');
	// Only the panel of the selected commit reads the provenance.
	expect(provenance).toEqual([]);

	await page.getByRole('button', { name: 'Details of v4', exact: true }).click();
	await expect(page).toHaveURL(/[?&]version=4/);
	const run = page.getByTestId('commit-panel').getByTestId('version-run');
	await expect(run).toContainText('pipelines / clean-orders');
	expect(provenance).toEqual(['?version=4']);
	await expect(run).toContainText('alice@example.org');
	await expect(run).toContainText('pipelines / clean-orders');
	await expect(run).toContainText('0198c3a1-run');
	const source = run.getByRole('link', { name: 'db1 › src' });
	await expect(source).toHaveAttribute(
		'href',
		'/projects/acme/tables/db1%24src?tab=versions&version=7',
	);
	await expect(run).toContainText('v7');
	// A table that no longer exists has no link.
	await expect(run.getByRole('link', { name: 'db1 › old' })).toHaveCount(0);
	await expect(run).toContainText('db1 › old');
	await expect(run).toContainText('v2 @ exp');
	await expect(run.getByTestId('run-incomplete')).toContainText('tables you cannot see');

	await page.getByRole('button', { name: 'Details of v5', exact: true }).click();
	await expect(page.getByTestId('commit-panel').getByTestId('version-run')).toContainText(
		'The catalog recorded no run for this version',
	);
});

test('a lineage edge opens the run that declared it on the Versions tab', async ({ page }) => {
	await seed(page, {
		[`GET /management/v1/table/${TABLE}/provenance?version=4`]: RUN_V4,
		[`GET /management/v1/table/${TABLE}/upstream`]: {
			table: 'db1$t',
			uuid: 'u-t',
			direction: 'upstream',
			depth: 20,
			tables: [{ uuid: 'u-src', name: 'db1$src', standing: true, depth: 1, via_hidden: false }],
			links: [
				{
					output: 'u-t',
					input: 'u-src',
					first_declared_at: '2026-12-01T10:00:00Z',
					commit: { version: 4, committed_at: '2026-12-01T10:00:00Z', job: 'clean-orders' },
				},
			],
			complete: true,
		},
		[`GET /management/v1/table/${TABLE}/downstream`]: {
			table: 'db1$t',
			uuid: 'u-t',
			direction: 'downstream',
			depth: 20,
			tables: [{ uuid: 'u-out', name: 'db1$out', standing: true, depth: 1, via_hidden: false }],
			links: [
				{
					output: 'u-out',
					input: 'u-t',
					first_declared_at: '2026-12-02T10:00:00Z',
					commit: { version: 9, committed_at: '2026-12-02T10:00:00Z', job: 'publish' },
				},
			],
			complete: true,
		},
	});
	await page.goto('/projects/acme/tables/db1%24t?tab=lineage');
	const lineage = page.getByTestId('table-lineage');
	await expect(lineage.getByRole('link', { name: /publish · v9/ })).toHaveAttribute(
		'href',
		'/projects/acme/tables/db1%24out?tab=versions&version=9',
	);
	await lineage.getByRole('link', { name: /clean-orders · v4/ }).click();
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/db1%24t\?tab=versions&version=4$/);
	await expect(page.getByTestId('commit-panel')).toContainText('v4');
	await expect(page.getByTestId('version-run')).toContainText('pipelines / clean-orders');
});
