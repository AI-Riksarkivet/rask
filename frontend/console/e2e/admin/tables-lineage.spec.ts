import { expect, test, type Locator, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { tableStats } from '../table-figures';

// A table's Lineage tab, which draws the catalog's `upstream` and `downstream` answers as one graph.

const TABLE = 'db1%24t'; // `db1$t` in a URL
const PAGE = `/projects/acme/tables/${TABLE}`;
const UPSTREAM_DOOR = `GET /management/v1/table/${TABLE}/upstream`;
const DOWNSTREAM_DOOR = `GET /management/v1/table/${TABLE}/downstream`;
const PROVENANCE_DOOR = `GET /management/v1/table/${TABLE}/provenance`;

const ROUTES = {
	[`POST /v1/table/${TABLE}/describe`]: {
		version: 6,
		location: 's3://lance-catalog/db1$t',
		schema: { fields: [{ name: 'id', type: { type: 'int64' }, nullable: false }] },
	},
	[`POST /v1/table/${TABLE}/stats`]: tableStats(1),
	[`POST /v1/table/${TABLE}/tags/list`]: { tags: {} },
	[`POST /v1/table/${TABLE}/branches/list`]: { branches: {} },
	[`POST /v1/table/${TABLE}/index/list`]: { indexes: [] },
	[`POST /management/v1/table/${TABLE}/policy/describe`]: {
		kind: 'table',
		id: 'db1$t',
		set: false,
	},
	[`GET /management/v1/table/${TABLE}/history`]: {
		table: 'db1$t',
		versions: [
			{
				version: 6,
				timestamp: '2023-12-06T10:00:00Z',
				operation: 'Append',
				recorded_operation: 'insert',
				job: 'clean-orders',
			},
		],
	},
};

const table = (name: string, depth: number | null, standing = true) => ({
	uuid: `u-${name}`,
	name: `db1$${name}`,
	standing,
	depth,
	via_hidden: depth === null,
});

const link = (input: string, output: string, job: string | null, version: number) => ({
	input: `u-${input}`,
	output: `u-${output}`,
	first_declared_at: '2023-12-01T10:00:00Z',
	commit: {
		version,
		committed_at: `2023-12-0${version}T10:00:00Z`,
		job,
		job_namespace: 'pipelines',
		author: 'dex~alice',
	},
});

const answer = (
	direction: 'upstream' | 'downstream',
	tables: ReturnType<typeof table>[] = [],
	links: ReturnType<typeof link>[] = [],
	complete = true,
) => ({ table: 'db1$t', uuid: 'u-t', direction, depth: 20, tables, links, complete });

/** `clean-orders` wrote two versions of the table, each from another source, and `load` lies one step behind. */
const UPSTREAM = answer(
	'upstream',
	[table('lines', 1), table('people', 1), table('raw', 2), table('dump', 3)],
	[
		link('lines', 't', 'clean-orders', 4),
		link('people', 't', 'clean-orders', 6),
		link('raw', 'lines', 'load', 2),
		link('dump', 'raw', 'fetch', 1),
	],
);
const DOWNSTREAM = answer('downstream', [table('out', 1)], [link('t', 'out', 'publish', 9)]);

const BUSY = { status: 429, body: { detail: 'too many lineage reads at once' } };

let token: string;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

test.use({ timezoneId: 'UTC' });

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await seed(page, ROUTES);
});

const sentence = (page: Page): Locator => page.getByTestId('lineage-sentence');
const graph = (page: Page): Locator => page.getByTestId('lineage-graph');
const tables = (page: Page): Locator => graph(page).locator('[data-slot="lineage-table"]');
const jobs = (page: Page): Locator => graph(page).locator('[data-slot="lineage-job"]');

/** The names on some chips, in no order that the reader would see. */
const names = async (chips: Locator): Promise<string[]> =>
	(
		await chips.locator('[data-slot="object-chip"] > span > span:last-child').allInnerTexts()
	).sort();

test('the tab opens with a sentence and one step, with each job once between the tables, and leads to a table and to a version', async ({
	page,
}) => {
	await seed(page, { [UPSTREAM_DOOR]: UPSTREAM, [DOWNSTREAM_DOOR]: DOWNSTREAM });
	await page.goto(PAGE);
	await page.getByRole('tab', { name: 'lineage' }).click();
	await expect(sentence(page)).toHaveText(
		't is written from 2 tables by the job clean-orders, last on 6 Dec 2023, 10:00. 1 table is written from it.',
	);
	await expect(page.getByRole('radio', { name: '1 step' })).toBeChecked();
	await expect.poll(() => names(tables(page))).toEqual(['lines', 'out', 'people', 't']);
	await expect.poll(() => names(jobs(page))).toEqual(['clean-orders', 'publish']);

	const chip = (name: string) => tables(page).getByRole('link', { name });
	await expect(chip('lines')).toHaveAttribute(
		'href',
		'/projects/acme/tables/db1%24lines?tab=lineage',
	);
	await expect(
		tables(page)
			.filter({ hasText: /^Table\s*t$/ })
			.getByRole('link'),
	).toHaveCount(0);
	// Read out, an arrow is named by its ends, and what fastens it to them is not there.
	for (const arrow of ['lines to clean-orders', 'clean-orders to t: v6'])
		await expect(graph(page).getByRole('img', { name: arrow, exact: true })).toHaveCount(1);
	await expect(graph(page).getByRole('button', { name: 'Handle' })).toHaveCount(0);
	const version = (name: string) => graph(page).getByRole('link', { name, exact: true });
	await expect(version('v9 of out')).toHaveAttribute(
		'href',
		'/projects/acme/tables/db1%24out?tab=versions&version=9',
	);
	await version('v6 of t').click();
	await expect(page).toHaveURL(new RegExp(`${TABLE}\\?tab=versions&version=6$`));
	await expect(page.getByTestId('version-panel')).toContainText('Rows added');
});

test('a person shows two steps of the lineage, or all of it', async ({ page }) => {
	await seed(page, { [UPSTREAM_DOOR]: UPSTREAM, [DOWNSTREAM_DOOR]: DOWNSTREAM });
	await page.goto(`${PAGE}?tab=lineage`);
	await page.getByRole('radio', { name: '2 steps' }).click();
	await expect.poll(() => names(tables(page))).toEqual(['lines', 'out', 'people', 'raw', 't']);
	await expect.poll(() => names(jobs(page))).toEqual(['clean-orders', 'load', 'publish']);
	await page.getByRole('radio', { name: 'All' }).click();
	await expect
		.poll(() => names(tables(page)))
		.toEqual(['dump', 'lines', 'out', 'people', 'raw', 't']);
	await expect.poll(() => names(jobs(page))).toEqual(['clean-orders', 'fetch', 'load', 'publish']);
});

test('a name that comes late changes the words, and the drawing stays on view meanwhile', async ({
	page,
}) => {
	const { promise: asked, resolve: tell } = Promise.withResolvers<void>();
	await page.route('**/management/v1/principals/names', async (route) => {
		await asked;
		await route.fulfill({
			json: {
				names: [{ key: 'dex~alice', display_name: 'Alice', email: null }],
				complete: true,
			},
		});
	});
	await seed(page, { [UPSTREAM_DOOR]: UPSTREAM, [DOWNSTREAM_DOOR]: DOWNSTREAM });
	await page.goto(`${PAGE}?tab=lineage`);
	const written = graph(page).getByRole('link', { name: 'v6 of t', exact: true });
	await expect(written).toHaveAttribute('title', /by dex~alice$/);

	// Svelte Flow hides a node while it does not know its size, for a frame that no look at the page would catch.
	await graph(page).evaluate((box) => {
		new MutationObserver(() => {
			for (const chip of box.querySelectorAll<HTMLElement>('.svelte-flow__node'))
				if (chip.style.visibility === 'hidden') box.dataset.hid = 'a table';
		}).observe(box, { subtree: true, attributeFilter: ['style'] });
	});
	tell();
	await expect(written).toHaveAttribute('title', /by Alice$/);
	await expect(graph(page)).not.toHaveAttribute('data-hid');
});

test('what the reader may not see is said, a table behind it is joined through it, and a gone table has no link', async ({
	page,
}) => {
	await seed(page, {
		[UPSTREAM_DOOR]: answer(
			'upstream',
			[table('lines', 1, false), table('people', 1), table('far', null)],
			[link('lines', 't', 'clean-orders', 4), link('people', 't', null, 5)],
			false,
		),
		[DOWNSTREAM_DOOR]: answer('downstream', [], [], false),
	});
	await page.goto(`${PAGE}?tab=lineage`);
	await expect(sentence(page)).toHaveText(
		't is written from 2 tables by the job clean-orders and by writes that named no job, last on 5 Dec 2023, 10:00. Tables that are not shown are written from it.',
	);
	await expect(page.getByTestId('lineage-incomplete')).toHaveText(
		'Some tables are not shown: you may not see them, or they no longer exist.',
	);
	const gone = tables(page).filter({ hasText: 'lines' });
	await expect(gone).toContainText('that is gone');
	await expect(gone.getByRole('link')).toHaveCount(0);

	await page.getByRole('radio', { name: 'All' }).click();
	await expect(graph(page).getByText('via a table not shown')).toBeVisible();
	await expect(tables(page).getByRole('link', { name: 'far' })).toBeVisible();
});

test('a clone says which table it came from, and not that its sources are hidden where one is', async ({
	page,
}) => {
	const cloned = { ...link('first', 't', null, 1), commit: null };
	await seed(page, {
		[UPSTREAM_DOOR]: { ...answer('upstream', [table('first', 1)], [], false), links: [cloned] },
		[DOWNSTREAM_DOOR]: answer('downstream'),
	});
	await page.goto(`${PAGE}?tab=lineage`);
	await expect(sentence(page)).toHaveText(
		't is a clone of first. No other table names it as a source.',
	);
	await expect(graph(page).getByText('clone', { exact: true })).toBeVisible();
});

test('a side that could not be read says why beside what the other answered, and is read again by itself', async ({
	page,
}) => {
	await page.clock.install();
	await seed(page, { [UPSTREAM_DOOR]: BUSY, [DOWNSTREAM_DOOR]: DOWNSTREAM });
	await page.goto(`${PAGE}?tab=lineage`);
	const failed = page.getByTestId('table-lineage').getByTestId('read-failed');
	await expect(failed).toContainText(
		'What it was written from could not be read: the catalog is busy (HTTP 429).',
	);
	await expect(sentence(page)).toHaveText('1 table is written from it.');
	await expect.poll(() => names(tables(page))).toEqual(['out', 't']);

	await seed(page, { [UPSTREAM_DOOR]: UPSTREAM });
	await page.clock.fastForward('00:30');
	await expect(sentence(page)).toContainText('t is written from 2 tables');
	await expect(failed).toHaveCount(0);
});

for (const { what, run, words } of [
	{
		what: 'whose job named no source',
		run: { job: 'clean-orders', job_namespace: 'pipelines', run_id: '0198c3a1-run' },
		words:
			'The job clean-orders did not name the tables it read when it wrote t, and no other table names t as a source.',
	},
	{
		what: 'written without a job',
		run: {},
		words:
			'The last write of t names no job and no source table, and no other table names t as a source.',
	},
]) {
	test(`a table ${what} says so where its lineage would be drawn`, async ({ page }) => {
		await seed(page, {
			[UPSTREAM_DOOR]: answer('upstream'),
			[DOWNSTREAM_DOOR]: answer('downstream'),
			[PROVENANCE_DOOR]: {
				table: 'db1$t',
				uuid: 'u-t',
				version: 6,
				operation: 'insert',
				author: 'dex~alice',
				committed_at: '2023-12-06T10:00:00Z',
				inputs: [],
				complete: true,
				...run,
			},
		});
		await page.goto(`${PAGE}?tab=lineage`);
		await expect(page.getByTestId('lineage-empty')).toHaveText(
			`${words} Once a job names the tables it reads, they are drawn here.`,
		);
		await expect(graph(page)).toHaveCount(0);
	});
}
