import { expect, test, type Locator, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { tableStats } from '../table-figures';

// A table's Versions tab, and the line under its name that says who last wrote it, against the mock catalog.

type Body = Record<string, unknown>;

const TABLE = 'db1%24t';
const PAGE = `/projects/acme/tables/${TABLE}`;
const HISTORY_DOOR = `GET /management/v1/table/${TABLE}/history`;
const PROVENANCE_DOOR = `GET /management/v1/table/${TABLE}/provenance`;
/** The read of the newest version that a restore makes first. */
const TIP_DOOR = `${HISTORY_DOOR}?limit=1`;

const ALICE = 'dex~alice';
const MAINTENANCE = 'kubernetes~system:serviceaccount:rask:rask-maintenance';

const at = (minute: number): string => `2023-11-14T22:${String(minute).padStart(2, '0')}:00+00:00`;

/** Newest first, as the catalog answers: a field without a value is absent, and so is all that it records itself (the
 *  author, the run, its own name for the operation) from a version it did not record. */
const VERSIONS: (Body & { version: number })[] = [
	{
		version: 10,
		operation: 'Restore',
		recorded_operation: 'restore_table',
		restored_from: 4,
		rows: 1120,
		rows_changed: -118,
		author: ALICE,
	},
	{
		version: 9,
		operation: 'Rewrite',
		recorded_operation: 'compact_table',
		rows: 1238,
		rows_changed: 0,
		author: MAINTENANCE,
	},
	// Lance has one name for building an index and for removing it.
	{
		version: 8,
		operation: 'CreateIndex',
		recorded_operation: 'drop_index',
		rows: 1238,
		rows_changed: 0,
		author: ALICE,
	},
	{ version: 7, operation: 'CreateIndex', rows: 1238, rows_changed: 0 },
	{
		version: 6,
		operation: 'UpdateConfig',
		recorded_operation: 'update_schema_metadata',
		rows: 1238,
		rows_changed: 0,
		author: ALICE,
	},
	{
		version: 5,
		operation: 'Update',
		recorded_operation: 'merge_insert',
		update_mode: 'rewrite_rows',
		fields_modified: 0,
		updated_fragments: 1,
		rows: 1238,
		rows_changed: 118,
		author: ALICE,
		job: 'clean-orders',
		job_namespace: 'pipelines',
		run_id: '0198c3a1-0000-7000-8000-000000000005',
	},
	{
		version: 4,
		operation: 'Delete',
		recorded_operation: 'delete',
		predicate: 'id = 2',
		rows: 1120,
		rows_changed: -120,
		author: ALICE,
	},
	{
		version: 3,
		operation: 'Merge',
		recorded_operation: 'add_columns',
		schema_set: true,
		rows: 1240,
		rows_changed: 0,
		author: ALICE,
	},
	{ version: 2, operation: 'Append', rows: 1240, rows_changed: 1240 },
	{ version: 1, operation: 'Overwrite', schema_set: true, rows: 0 },
].map((row) => ({ timestamp: at(row.version), ...row }));

const history = (versions: Body[], more: Body = {}): Body => ({
	table: 'db1$t',
	versions,
	...more,
});

/** The commit behind a version. */
const commit = (version: number, more: Body = {}): Body => ({
	table: 'db1$t',
	uuid: 'u-t',
	version,
	operation: 'merge_insert',
	author: ALICE,
	committed_at: at(version),
	inputs: [],
	complete: true,
	...more,
});
const RUN = {
	job: 'clean-orders',
	job_namespace: 'pipelines',
	run_id: '0198c3a1-0000-7000-8000-000000000005',
};
const SOURCE = { uuid: 'u-src', name: 'db1$src', standing: true, version: 7 };
const GONE = { uuid: 'u-old', name: 'db1$old', standing: false, version: 2, branch: 'exp' };

const DOWN = { status: 503, body: { detail: 'Service Unavailable' } };

const DESCRIBE = {
	version: 10,
	location: 's3://lance-catalog/db1$t',
	schema: { fields: [{ name: 'id', type: { type: 'int64' }, nullable: false }] },
	metadata: {},
};

const ROUTES: Record<string, unknown> = {
	[`POST /v1/table/${TABLE}/describe`]: DESCRIBE,
	[`POST /v1/table/${TABLE}/stats`]: tableStats(1120, 1),
	[`POST /v1/table/${TABLE}/tags/list`]: { tags: { blessed: { version: 3, manifestSize: 512 } } },
	[`POST /v1/table/${TABLE}/branches/list`]: { branches: {} },
	[`POST /v1/table/${TABLE}/index/list`]: { indexes: [] },
	[`POST /management/v1/table/${TABLE}/policy/describe`]: {
		kind: 'table',
		id: 'db1$t',
		set: false,
	},
	[`POST /v1/table/${TABLE}/restore`]: {},
	[HISTORY_DOOR]: history(VERSIONS),
};

/** The same once someone else has written v11. */
const ELSEWHERE: Record<string, unknown> = {
	[`POST /v1/table/${TABLE}/describe`]: { ...DESCRIBE, version: 11 },
	[HISTORY_DOOR]: history([
		{ version: 11, timestamp: at(11), operation: 'Append', rows: 1121 },
		...VERSIONS,
	]),
	[PROVENANCE_DOOR]: commit(11, RUN),
};

let token: string;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

const callsTo = async (page: Page, path: string): Promise<Body[]> => {
	const res = await page.request.get(`${MOCK_CATALOG}/__mock/calls`, {
		headers: { authorization: `Bearer ${token}` },
	});
	const { calls } = (await res.json()) as { calls: (Body & { path: string })[] };
	return calls.filter((call) => call.path.startsWith(path));
};

test.use({ timezoneId: 'UTC' });

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await seed(page, ROUTES);
	await page.request.post(`${MOCK_CATALOG}/__mock/names`, {
		data: { bearer: token, names: { [ALICE]: { display_name: 'Alice Ek', email: null } } },
	});
});

const openVersions = (page: Page, query = '') => page.goto(`${PAGE}?tab=versions${query}`);
const rows = (page: Page): Locator => page.getByTestId('version-list').getByRole('option');
const row = (page: Page, version: number): Locator =>
	rows(page).filter({ has: page.getByText(`v${version}`, { exact: true }) });
const panelOf = (page: Page): Locator => page.getByTestId('version-panel');

test('versions are listed newest first, each by what it did, who or which job wrote it, and the rows it added or removed', async ({
	page,
}) => {
	await openVersions(page);
	await expect(rows(page)).toHaveText([
		'v10 Went back to v4 Alice Ek Latest −118 −118 rows 14 Nov 2023, 22:10',
		'v9 Files compacted rask-maintenance 14 Nov 2023, 22:09',
		'v8 Index removed Alice Ek 14 Nov 2023, 22:08',
		'v7 Index built Nobody named 14 Nov 2023, 22:07',
		'v6 Properties changed Alice Ek 14 Nov 2023, 22:06',
		'v5 Rows added or changed clean-orders +118 +118 rows 14 Nov 2023, 22:05',
		'v4 Rows deleted Alice Ek −120 −120 rows 14 Nov 2023, 22:04',
		'v3 Columns added Alice Ek blessed 14 Nov 2023, 22:03',
		'v2 Rows added Nobody named +1,240 +1,240 rows 14 Nov 2023, 22:02',
		'v1 Table created Nobody named 14 Nov 2023, 22:01',
	]);
	await expect(row(page, 10).getByRole('time')).toHaveAttribute('title', '2023-11-14 22:10:00 UTC');
});

test('the chosen version stands beside the list, chosen by a click, by the keyboard or by the address', async ({
	page,
}) => {
	await openVersions(page);
	const panel = panelOf(page);
	const heading = panel.getByRole('heading', { level: 3 });
	await expect(heading).toHaveText('v10 Went back to v4 Latest');
	await expect(row(page, 10)).toHaveAttribute('aria-selected', 'true');

	await row(page, 4).click();
	await expect(page).toHaveURL(/\?tab=versions&version=4$/);
	await expect(heading).toHaveText('v4 Rows deleted');
	await expect(panel).toContainText('It holds 1,120 rows, 120 fewer than v3.');
	await expect(panel).toContainText('The rows where id = 2');

	await page.keyboard.press('ArrowDown');
	await expect(row(page, 3)).toBeFocused();
	await page.keyboard.press('Enter');
	await expect(heading).toHaveText('v3 Columns added blessed');
	await expect(panel).toContainText('It holds 1,240 rows, as many as v2.');

	await page.reload();
	await expect(page.getByRole('tab', { name: 'versions' })).toHaveAttribute(
		'aria-selected',
		'true',
	);
	await expect(heading).toHaveText('v3 Columns added blessed');
	await expect(row(page, 3)).toHaveAttribute('aria-selected', 'true');
	await expect(rows(page).and(page.locator('[aria-selected="true"]'))).toHaveCount(1);
});

test('a version that changed the columns names them, and one that only tidied the table asks for no source', async ({
	page,
}) => {
	const id = { name: 'id', type: { type: 'int64' }, nullable: false };
	const caption = { name: 'caption', type: { type: 'utf8' }, nullable: true };
	await page.route(`**/v1/table/${TABLE}/describe*`, async (route) => {
		const { version } = (route.request().postDataJSON() ?? {}) as { version?: number };
		if (version === undefined) return route.fallback();
		await route.fulfill({
			json: { version, schema: { fields: version < 3 ? [id] : [id, caption] } },
		});
	});
	await openVersions(page, '&version=3');
	const panel = panelOf(page);
	const changed = panel.getByRole('table', { name: 'The columns v3 changed' });
	await expect(changed.getByRole('row', { name: /caption/ })).toContainText('added');
	await expect(changed.getByText('id', { exact: true })).toHaveCount(0);
	await expect(panel.getByRole('heading', { name: 'Made from' })).toBeVisible();

	await row(page, 9).click();
	await expect(panel).toContainText('by rask-maintenance');
	await expect(panel.getByRole('heading', { name: 'Made from' })).toHaveCount(0);
});

test('the technical details of a version give every field the catalog sent, under its own name', async ({
	page,
}) => {
	await openVersions(page, '&version=5');
	const panel = panelOf(page);
	await panel.getByRole('button', { name: 'Run id and technical details' }).click();
	await expect(panel.getByRole('term')).toHaveText([
		'run',
		'job namespace',
		'operation',
		'recorded_operation',
		'update_mode',
		'fields_modified',
		'updated_fragments',
	]);
	await expect(panel.getByRole('definition')).toHaveText([
		RUN.run_id,
		'pipelines',
		'Update',
		'merge_insert',
		'rewrite_rows',
		'0',
		'1',
	]);
});

test('a person narrows the list to one kind of change, to what set the columns, or by a word', async ({
	page,
}) => {
	await openVersions(page);
	const show = async (option: string): Promise<void> => {
		await page.getByLabel('Show', { exact: true }).click();
		await page.getByRole('option', { name: option, exact: true }).click();
	};
	await show('Rows deleted (1)');
	await expect(rows(page)).toHaveText([/^v4/]);
	await show('Sets the columns (2)');
	await expect(rows(page)).toHaveText([/^v3/, /^v1/]);
	await show('All versions (10)');
	await expect(rows(page)).toHaveCount(10);

	const search = page.getByLabel('Search the versions');
	for (const [word, found] of [
		['Clean-orders', [/^v5/]],
		['blessed', [/^v3/]],
		['maintenance', [/^v9/]],
	] as const) {
		await search.fill(word);
		await expect(rows(page)).toHaveText([...found]);
	}
	await search.fill('nothing like it');
	await expect(page.getByTestId('versions')).toContainText('No version matches.');
});

test('a version was made from the tables its job read, each a link while it stands, and what is missing is said', async ({
	page,
}) => {
	const itself = { uuid: 'u-t', name: 'db1$t', standing: true, version: 4 };
	await seed(page, {
		[`${PROVENANCE_DOOR}?version=5`]: commit(5, {
			...RUN,
			inputs: [SOURCE, GONE, itself],
			complete: false,
		}),
	});
	await openVersions(page, '&version=5');
	const made = panelOf(page).getByTestId('made-from');
	await expect(made.getByRole('listitem')).toHaveText([
		'Table v7 src',
		'Table v2 on exp, gone old',
		'Table v4 t',
		'Tables not shown',
	]);
	await expect(made).toContainText(/Job\s*clean-orders\s*v5/);
	await expect(made.getByRole('link')).toHaveCount(2);
	await expect(panelOf(page).getByTestId('run-incomplete')).toContainText('you may not see them');
	await expect(panelOf(page).getByRole('button', { name: `Copy ${ALICE}` })).toBeVisible();

	// As narrow as a panel of the workbench may be.
	await made.evaluate((el) => (el.style.width = '260px'));
	const whole = (name: string) =>
		made.getByText(name).evaluate((el) => el.scrollWidth <= el.clientWidth);
	await expect.poll(() => whole('clean-orders')).toBe(true);

	await made.getByRole('link', { name: /src/ }).click();
	await expect(page).toHaveURL(/\/tables\/db1%24src\?tab=versions&version=7$/);
});

test('a version made from many tables shows six, and all of them on asking', async ({ page }) => {
	const inputs = Array.from({ length: 8 }, (_, i) => ({
		uuid: `u-${i}`,
		name: `db1$part${i}`,
		standing: true,
		version: 1,
	}));
	await seed(page, { [`${PROVENANCE_DOOR}?version=5`]: commit(5, { ...RUN, inputs }) });
	await openVersions(page, '&version=5');
	const made = panelOf(page).getByTestId('made-from');
	await expect(made.getByRole('listitem')).toHaveCount(6);
	await panelOf(page).getByRole('button', { name: 'Show all 8 tables' }).click();
	await expect(made.getByRole('listitem')).toHaveCount(8);
});

test('a version whose sources or job were not named, or not recorded, says which', async ({
	page,
}) => {
	await seed(page, {
		[`${PROVENANCE_DOOR}?version=5`]: commit(5, RUN),
		[`${PROVENANCE_DOOR}?version=4`]: commit(4),
	});
	await openVersions(page, '&version=5');
	const panel = panelOf(page);
	await expect(panel.getByTestId('made-from').getByRole('listitem')).toHaveText(
		'No source table named',
	);
	await row(page, 4).click();
	await expect(panel).toContainText('No job and no source table were named when it was written.');
	await row(page, 2).click();
	await expect(panel).toContainText('The catalog did not record what it was made from.');
	await expect(panel).toContainText('by nobody the catalog recorded');
});

test('a version whose sources could not be read says why, and reads them once the catalog answers', async ({
	page,
}) => {
	await page.clock.install();
	const door = `${PROVENANCE_DOOR}?version=5`;
	await seed(page, { [door]: DOWN });
	await openVersions(page, '&version=5');
	const failed = panelOf(page).getByTestId('read-failed');
	await expect(failed).toContainText(
		'What it was made from could not be read: the catalog is unavailable (HTTP 503).',
	);
	await seed(page, { [door]: commit(5, { ...RUN, inputs: [SOURCE] }) });
	await page.clock.fastForward('00:30');
	await expect(panelOf(page).getByTestId('made-from')).toContainText('src');
	await expect(failed).toHaveCount(0);
});

for (const { what, query, routes, title, words } of [
	{
		what: 'older than the ones listed',
		query: '&version=1',
		routes: {
			[HISTORY_DOOR]: history(VERSIONS.slice(0, 3), { page_token: 'below-v8' }),
			[`${PROVENANCE_DOOR}?version=1`]: commit(1, { ...RUN, operation: 'create_table' }),
		},
		title: 'v1 Table created',
		words: 'It is older than the newest 3, which are the ones listed.',
	},
	{
		what: 'that a clean-up removed',
		query: '&version=1',
		routes: { [HISTORY_DOOR]: history(VERSIONS.slice(0, 9)) },
		title: 'v1',
		words:
			'It is not a version of the table now: a clean-up removed it, or it never was one. The catalog recorded nothing of it.',
	},
	{
		what: 'newer than any that the page has read',
		query: '&version=77',
		routes: {},
		title: 'v77',
		words:
			'The latest version that this page has read is v10. Reload to see whether there is a newer one.',
	},
	{
		what: 'on a branch that is gone',
		query: '&version=3&branch=exp',
		routes: {
			[`${PROVENANCE_DOOR}?version=3&branch=exp`]: {
				status: 404,
				body: { code: 22, detail: 'branch exp not found' },
			},
		},
		title: 'v3 on exp',
		words: 'The table has no branch exp now, so nothing is known of this version.',
	},
	{
		// Main has a v3 of its own.
		what: 'on a branch',
		query: '&version=3&branch=exp',
		routes: {
			[`${PROVENANCE_DOOR}?version=3&branch=exp`]: commit(3, { ...RUN, branch: 'exp' }),
		},
		title: 'v3 on exp Rows changed',
		words: 'It is on the branch exp. The list shows the versions of main.',
	},
]) {
	test(`an address opens a version ${what}, says so, and offers no tag or restore of it`, async ({
		page,
	}) => {
		await seed(page, routes);
		await openVersions(page, query);
		const panel = panelOf(page);
		await expect(panel.getByRole('heading', { level: 3 })).toHaveText(title);
		await expect(panel).toContainText(words);
		await expect(panel.getByTestId('read-failed')).toHaveCount(0);
		await expect(rows(page).first()).toBeVisible();
		await expect(rows(page).and(page.locator('[aria-selected="true"]'))).toHaveCount(0);
		// The rights are known once this one is offered.
		await expect(page.getByRole('button', { name: 'Create tag' })).toBeVisible();
		await expect(panel.getByRole('button', { name: 'Tag', exact: true })).toHaveCount(0);
		await expect(panel.getByRole('button', { name: 'Restore', exact: true })).toHaveCount(0);
	});
}

for (const { answer, words } of [
	{ answer: { status: 404, body: { detail: 'Not Found' } }, words: 'were not found' },
	{
		answer: { status: 403, body: { detail: 'forbidden' } },
		words: 'You may not see the versions of this table',
	},
	{
		answer: DOWN,
		words: 'The versions could not be read: the catalog is unavailable (HTTP 503).',
	},
	// `version` must be a number.
	{
		answer: history([{ ...VERSIONS[0], version: 'ten' }]),
		words: 'The catalog’s answer could not be read',
	},
]) {
	test(`where the list cannot be shown, "${words}" stands in its place, and the version the address names still opens`, async ({
		page,
	}) => {
		await seed(page, {
			[HISTORY_DOOR]: answer,
			[`${PROVENANCE_DOOR}?version=5`]: commit(5, RUN),
		});
		await openVersions(page, '&version=5');
		await expect(page.getByTestId('versions-problem')).toContainText(words);
		await expect(page.getByTestId('version-list')).toHaveCount(0);
		await expect(panelOf(page).getByTestId('made-from')).toContainText('clean-orders');
	});
}

/** The rows from one version down to another, none of them left out and none twice. */
const listed = (newest: number, oldest: number): RegExp[] =>
	Array.from({ length: newest - oldest + 1 }, (_, i) => new RegExp(`^v${newest - i} `));

test('older versions load on asking, and none is left out though someone wrote the table meanwhile', async ({
	page,
}) => {
	const path = `/management/v1/table/${TABLE}/history`;
	const below = (version: number) => `${HISTORY_DOOR}?limit=50&page_token=below-v${version}`;
	await page.clock.install();
	await seed(page, {
		[HISTORY_DOOR]: history(VERSIONS.slice(0, 7), { page_token: 'below-v4' }),
		[below(4)]: history(VERSIONS.slice(7)),
	});
	await openVersions(page);
	await expect(rows(page)).toHaveText(listed(10, 4));
	expect(await callsTo(page, path)).toMatchObject([{ path: `${path}?limit=50` }]);
	const search = page.getByLabel('Search the versions');
	await search.fill('nothing like it');
	await expect(page.getByTestId('versions')).toContainText(
		'None of the newest 7 versions matches.',
	);
	await search.clear();

	// Asking for older versions reads the newest page again, and the write has moved where that page ends.
	const written = { version: 11, timestamp: at(11), operation: 'Append', rows: 1121 };
	await seed(page, {
		[HISTORY_DOOR]: history([written, ...VERSIONS.slice(0, 6)], { page_token: 'below-v5' }),
		[below(5)]: history(VERSIONS.slice(6)),
	});
	await page.clock.fastForward('00:10');
	const older = page.getByRole('button', { name: 'Load 50 older versions' });
	await older.click();
	await expect(rows(page)).toHaveText(listed(11, 5));
	await older.click();
	await expect(rows(page)).toHaveText(listed(11, 1));
	await expect(older).toHaveCount(0);
});

test('a list that a clean-up shortened says so, and one that begins at a clone does not', async ({
	page,
}) => {
	const gone = page.getByTestId('versions-gone');
	await seed(page, {
		[HISTORY_DOOR]: history(VERSIONS.filter(({ version }) => version !== 7)),
	});
	await openVersions(page);
	await expect(gone).toHaveText('The versions that are not listed were removed to free space.');

	await seed(page, {
		[HISTORY_DOOR]: history([
			{ version: 10, timestamp: at(10), operation: 'Append', rows: 1241, rows_changed: 1 },
			{ version: 9, timestamp: at(9), operation: 'Clone', rows: 1240 },
		]),
	});
	await openVersions(page, '&version=9');
	const panel = panelOf(page);
	await expect(panel.getByRole('heading', { level: 3 })).toHaveText('v9 Cloned from another table');
	await expect(panel).toContainText('It holds 1,240 rows.');
	await expect(panel).toContainText('Lineage shows the table that it was cloned from.');
	await expect(gone).toHaveCount(0);
});

test('a version that a link on the page opens is brought on view in the list', async ({ page }) => {
	await page.setViewportSize({ width: 1440, height: 1000 });
	await seed(page, {
		[HISTORY_DOOR]: history(
			Array.from({ length: 40 }, (_, i) => ({
				version: 40 - i,
				timestamp: at(0),
				operation: 'Append',
			})),
		),
		[PROVENANCE_DOOR]: commit(2, RUN),
	});
	await openVersions(page);
	await expect(row(page, 40)).toBeInViewport();
	await expect(row(page, 2)).not.toBeInViewport();
	await page.getByTestId('last-written').getByRole('link').click();
	await expect(row(page, 2)).toBeInViewport();
});

test('Reload reads the newest versions, and the line under the table’s name with them', async ({
	page,
}) => {
	await seed(page, { [PROVENANCE_DOOR]: commit(5, RUN) });
	await openVersions(page);
	const line = page.getByTestId('last-written');
	await expect(line).toContainText('14 Nov 2023, 22:05');
	const written = { version: 11, timestamp: at(11), operation: 'Append' };
	await seed(page, {
		[HISTORY_DOOR]: history([written, ...VERSIONS]),
		[PROVENANCE_DOOR]: commit(11, RUN),
	});
	await page.getByRole('button', { name: 'Reload' }).click();
	await expect(rows(page)).toHaveText(listed(11, 1));
	await expect(line).toContainText('14 Nov 2023, 22:11');
});

test('a version written since the page was read is in the list and in the line under the table’s name alike', async ({
	page,
}) => {
	await page.clock.install();
	await seed(page, { [PROVENANCE_DOOR]: commit(10, RUN) });
	await page.goto(PAGE);
	const line = page.getByTestId('last-written');
	await expect(line).toContainText('14 Nov 2023, 22:10');
	await seed(page, ELSEWHERE);
	await page.clock.fastForward('00:10');
	await page.getByRole('tab', { name: 'versions' }).click();
	await expect(rows(page)).toHaveText(listed(11, 1));
	await expect(line).toContainText('14 Nov 2023, 22:11');
});

test('a refused tag says why, though a version was written since the page was read', async ({
	page,
}) => {
	await page.clock.install();
	await openVersions(page);
	await panelOf(page).getByRole('button', { name: 'Tag', exact: true }).click();
	const dialog = page.getByRole('dialog', { name: 'Tag version 10' });
	await dialog.getByLabel('Tag name').fill('blessed');
	await seed(page, {
		...ELSEWHERE,
		[`POST /v1/table/${TABLE}/tags/create`]: {
			status: 409,
			body: { code: 9, detail: "tag 'blessed' already exists" },
		},
	});
	await page.clock.fastForward('00:10');
	await dialog.getByRole('button', { name: 'Create tag' }).click();
	await expect(page.getByTestId('version-list')).toContainText('v11');
	await expect(dialog.getByRole('alert')).toHaveText('A tag of that name already exists.');
});

test('a restore writes the version that was confirmed, though the page shows another by then', async ({
	page,
}) => {
	await seed(page, { [PROVENANCE_DOOR]: commit(5, RUN) });
	let answer = (): void => {};
	const held = new Promise<void>((resolve) => (answer = resolve));
	await page.route(/\/history\?limit=1$/, async (route) => {
		await held;
		await route.continue();
	});
	await openVersions(page);
	await page.getByTestId('last-written').getByRole('link').click();
	await panelOf(page).getByRole('button', { name: 'Restore', exact: true }).click();
	await page.getByRole('alertdialog').getByRole('button', { name: 'Restore v5' }).click();
	await page.goBack();
	await expect(panelOf(page).getByRole('heading', { level: 3 })).toContainText('v10');
	answer();
	await expect(page.locator('[data-sonner-toast]')).toContainText('Restored v5');
	expect(await callsTo(page, `/v1/table/${TABLE}/restore`)).toMatchObject([
		{ body: { version: 5 } },
	]);
});

/** Opens the restore of v2 and confirms it. */
async function restoreV2(page: Page): Promise<Locator> {
	await openVersions(page, '&version=2');
	await panelOf(page).getByRole('button', { name: 'Restore', exact: true }).click();
	const dialog = page.getByRole('alertdialog', { name: 'Restore version 2' });
	await dialog.getByRole('button', { name: 'Restore v2' }).click();
	return dialog;
}

test('a restore is refused when someone wrote the table since the page was read', async ({
	page,
}) => {
	await seed(page, {
		[TIP_DOOR]: history([{ version: 11, timestamp: at(11), operation: 'Append' }]),
	});
	const dialog = await restoreV2(page);
	await expect(dialog.getByRole('alert')).toContainText('The table moved to v11');
	expect(await callsTo(page, `/v1/table/${TABLE}/restore`)).toEqual([]);
});

test('a restore that could not be checked against newer writes goes ahead and says so', async ({
	page,
}) => {
	await seed(page, { [TIP_DOOR]: DOWN });
	const dialog = await restoreV2(page);
	await expect(dialog).toHaveCount(0);
	await expect(page.getByRole('region', { name: 'Versions', exact: true })).toContainText(
		'Whether someone wrote the table meanwhile could not be checked before this restore',
	);
	expect(await callsTo(page, `/v1/table/${TABLE}/restore`)).toMatchObject([
		{ body: { version: 2 } },
	]);
});

test('under the table’s name, every tab says when it was last written, by whom, with which job and from which tables', async ({
	page,
}) => {
	await seed(page, {
		[PROVENANCE_DOOR]: commit(5, {
			...RUN,
			inputs: [
				SOURCE,
				GONE,
				{ uuid: 'u-t', name: 'db1$t', standing: true, version: 4 },
				{ uuid: 'u-more', name: 'db1$more', standing: true, version: 1 },
			],
			complete: false,
		}),
	});
	await page.goto(PAGE);
	const line = page.getByTestId('last-written');
	for (const tab of ['Overview', 'Preview', 'Versions', 'Lineage', 'Connect', 'Access']) {
		await page.getByRole('tab', { name: tab, exact: true }).click();
		await expect(page.getByRole('tab', { name: tab, exact: true })).toHaveAttribute(
			'aria-selected',
			'true',
		);
		await expect(line).toHaveText(
			'Last written 14 Nov 2023, 22:05 by Alice Ek with the job clean-orders, from src v7, old v2 on exp (gone), its own v4, 1 more and tables that are not shown.',
		);
	}
	const links = line.getByRole('link');
	await expect(links).toHaveText(['14 Nov 2023, 22:05', 'src v7', 'its own v4', '1 more']);
	const hrefs = await links.evaluateAll((all) => all.map((link) => link.getAttribute('href')));
	expect(hrefs).toEqual([
		`${PAGE}?tab=versions&version=5`,
		'/projects/acme/tables/db1%24src?tab=versions&version=7',
		`${PAGE}?tab=versions&version=4`,
		`${PAGE}?tab=versions&version=5`,
	]);
});

for (const { what, answer, words } of [
	{
		what: 'whose last write named no run',
		answer: commit(5),
		words: 'Last written 14 Nov 2023, 22:05 by Alice Ek. No job and no source table are named.',
	},
	{
		what: 'whose last write names a job and nobody',
		answer: commit(5, { ...RUN, author: null }),
		words:
			'Last written 14 Nov 2023, 22:05 with the job clean-orders. Who wrote it is not recorded. No source table is named.',
	},
	{
		what: 'with no recorded write',
		answer: {
			status: 404,
			body: {
				type: 'https://lance.org/problems/tableversionnotfounderror',
				detail: 'no write of db1$t is recorded',
			},
		},
		words: 'No write of this table is recorded.',
	},
	{
		what: 'whose last write could not be read',
		answer: DOWN,
		words: 'When it was last written could not be read right now.',
	},
]) {
	test(`a table ${what} says so under its name`, async ({ page }) => {
		await seed(page, { [PROVENANCE_DOOR]: answer });
		await page.goto(PAGE);
		await expect(page.getByTestId('last-written')).toHaveText(words);
	});
}
