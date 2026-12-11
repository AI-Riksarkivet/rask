import { expect, test, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';

// A table's Lineage tab, through the built app: the catalog's `upstream` and `downstream` answers
// seeded on the mock catalog and drawn as one graph, each table a link to its page, a table reached
// only through a hidden one drawn on a broken edge, the door's `complete: false` said in words, and a
// door's refusal stated beside what the other door answered.

const TABLE = 'db1%24t'; // the id as it reaches the catalog: encodeURIComponent('db1$t')

const DETAIL_ROUTES = {
	[`POST /v1/table/${TABLE}/describe`]: {
		version: 4,
		location: 's3://lance-catalog/db1$t',
		schema: { fields: [{ name: 'id', type: 'int64', nullable: false }] },
	},
	[`POST /v1/table/${TABLE}/stats`]: { num_rows: 1, total_bytes: 10, num_indices: 0 },
	[`POST /v1/table/${TABLE}/version/list`]: {
		versions: [{ version: 4, timestamp_millis: 1_700_000_000_000, manifest_size: 512 }],
	},
	[`POST /v1/table/${TABLE}/tags/list`]: { tags: {} },
	[`POST /v1/table/${TABLE}/branches/list`]: { branches: {} },
	[`POST /v1/table/${TABLE}/index/list`]: { indexes: [] },
	[`POST /management/v1/table/${TABLE}/policy/describe`]: {
		kind: 'table',
		id: 'db1$t',
		set: false,
	},
};

const UPSTREAM = {
	table: 'db1$t',
	uuid: 'u-t',
	direction: 'upstream',
	depth: 20,
	tables: [
		{ uuid: 'u-src', name: 'db1$src', standing: true, depth: 1, via_hidden: false },
		{ uuid: 'u-far', name: 'db1$far', standing: true, depth: null, via_hidden: true },
	],
	links: [
		{
			output: 'u-t',
			input: 'u-src',
			first_declared_at: '2026-12-01T10:00:00Z',
			commit: {
				version: 4,
				committed_at: '2026-12-01T10:00:00Z',
				operation: 'Append',
				job: 'clean-orders',
				run_id: '0198c3a1-run',
				author: 'user:alice',
			},
		},
	],
	complete: false,
};

const DOWNSTREAM_EMPTY = {
	table: 'db1$t',
	uuid: 'u-t',
	direction: 'downstream',
	depth: 20,
	tables: [],
	links: [],
	complete: true,
};

let token: string;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await seed(page, DETAIL_ROUTES);
});

test('draws what the table was written from, links each table, marks a hidden path and says the picture is incomplete', async ({
	page,
}) => {
	await seed(page, {
		[`GET /management/v1/table/${TABLE}/upstream`]: UPSTREAM,
		[`GET /management/v1/table/${TABLE}/downstream`]: DOWNSTREAM_EMPTY,
	});
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'lineage' }).click();
	await expect(page).toHaveURL(/\?tab=lineage$/);

	const lineage = page.getByTestId('table-lineage');
	await expect(lineage.getByTestId('lineage-upstream')).toHaveText('2 tables');
	await expect(lineage.getByTestId('lineage-downstream')).toHaveText('no table that you can see');
	await expect(lineage.getByTestId('lineage-incomplete')).toContainText(
		'This picture is incomplete',
	);

	// The step carries its commit: the job, the version written, the run.
	const step = lineage.locator('[data-slot="lineage-step"]', { hasText: 'clean-orders' });
	await expect(step).toContainText('clean-orders · v4');
	await expect(step).toContainText('run 0198c3a1-run');
	// The table reached only through a hidden one is joined by a broken edge that names nothing of it.
	await expect(
		page.locator('[data-slot="lineage-step"]', { hasText: 'through a table you cannot see' }),
	).toHaveCount(1);
	await expect(lineage.locator('[data-slot="lineage-node"][data-focus]')).toContainText('db1 › t');

	const source = lineage.getByRole('link', { name: /db1 › src/ });
	await expect(source).toHaveAttribute('href', '/projects/acme/tables/db1%24src?tab=lineage');
	await expect(lineage.getByRole('link', { name: /db1 › far/ })).toContainText(
		'through a table you cannot see',
	);
	await source.click();
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/db1%24src\?tab=lineage$/);
});

test('a refused door is stated beside what the other door answered, and a new depth is asked of the door', async ({
	page,
}) => {
	await seed(page, {
		[`GET /management/v1/table/${TABLE}/upstream`]: {
			status: 429,
			body: { detail: 'too many lineage reads at once' },
		},
		[`GET /management/v1/table/${TABLE}/downstream`]: DOWNSTREAM_EMPTY,
		[`GET /management/v1/table/${TABLE}/upstream?depth=3`]: {
			...UPSTREAM,
			depth: 3,
			complete: true,
		},
		[`GET /management/v1/table/${TABLE}/downstream?depth=3`]: { ...DOWNSTREAM_EMPTY, depth: 3 },
	});
	await page.goto('/projects/acme/tables/db1%24t?tab=lineage');

	const lineage = page.getByTestId('table-lineage');
	await expect(lineage.getByTestId('lineage-upstream')).toContainText(
		'could not be read (HTTP 429): too many lineage reads at once',
	);
	await expect(lineage.getByTestId('lineage-downstream')).toHaveText('no table that you can see');
	await expect(lineage.getByTestId('lineage-empty')).toHaveCount(0);

	await lineage.getByLabel('Links to follow').click();
	await page.getByRole('option', { name: '3', exact: true }).click();
	await expect(lineage.getByTestId('lineage-upstream')).toHaveText('2 tables');
	await expect(lineage.getByTestId('lineage-incomplete')).toHaveCount(0);
});

test('a table with no lineage says so in words', async ({ page }) => {
	await seed(page, {
		[`GET /management/v1/table/${TABLE}/upstream`]: { ...DOWNSTREAM_EMPTY, direction: 'upstream' },
		[`GET /management/v1/table/${TABLE}/downstream`]: DOWNSTREAM_EMPTY,
	});
	await page.goto('/projects/acme/tables/db1%24t?tab=lineage');
	await expect(page.getByTestId('lineage-empty')).toHaveText(
		'The catalog records no table this one was written from and none written from it.',
	);
});
