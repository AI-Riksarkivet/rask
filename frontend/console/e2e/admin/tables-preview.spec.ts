import { expect, test, type Page, type Route } from '@playwright/test';
import { Binary, Int32, Table, Utf8, tableToIPC, vectorFromArray } from 'apache-arrow';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';

// A table's Preview tab. It asks the catalog for the first rows, which come as an Arrow IPC file. Here apache-arrow builds
// that file.

const json = (route: Route, body: unknown, status = 200) =>
	route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

const TABLE = 'db1%24t';
const ABSENT = { status: 404, body: { detail: 'none' } };

/** Without `describe` the page shows nothing. Its other reads may answer 404. */
const DETAIL_ROUTES: Record<string, unknown> = {
	[`POST /v1/table/${TABLE}/describe`]: {
		version: 1,
		schema: { fields: [{ name: 'id', type: { type: 'int32' }, nullable: false }] },
	},
	[`POST /v1/table/${TABLE}/stats`]: ABSENT,
	[`POST /v1/table/${TABLE}/tags/list`]: ABSENT,
	[`POST /v1/table/${TABLE}/branches/list`]: ABSENT,
	[`POST /v1/table/${TABLE}/index/list`]: ABSENT,
	[`POST /management/v1/table/${TABLE}/policy/describe`]: {
		kind: 'table',
		id: decodeURIComponent(TABLE),
		set: false,
	},
};

function arrowFixture(): Buffer {
	const table = new Table({
		id: vectorFromArray([1, 2, 3], new Int32()),
		name: vectorFromArray(['alpha', 'beta', 'gamma'], new Utf8()),
		payload: vectorFromArray(
			[new Uint8Array(2048), new Uint8Array(512), new Uint8Array(64)],
			new Binary(),
		),
	});
	return Buffer.from(tableToIPC(table, 'file'));
}

function emptyFixture(): Buffer {
	const table = new Table({ id: vectorFromArray([], new Int32()) });
	return Buffer.from(tableToIPC(table, 'file'));
}

let token: string;
let queryBody: Record<string, unknown> | null;
let queryResponse: Buffer;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	queryBody = null;
	queryResponse = arrowFixture();
	await signIn(context, { token });
	await mockMe(page);
	await page.route('**/api/catalog/v1/table/*/query', (route) => {
		queryBody = route.request().postDataJSON() as Record<string, unknown>;
		return route.fulfill({
			status: 200,
			contentType: 'application/vnd.apache.arrow.file',
			body: queryResponse,
		});
	});
	await seed(page, DETAIL_ROUTES);
});

test('the preview tab posts a k-row query and renders the typed grid from real Arrow bytes', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'preview' }).click();
	// An empty `vector` asks for the first `k` rows.
	await expect.poll(() => queryBody).toEqual({ k: 50, vector: {} });
	const section = page.getByRole('region', { name: 'Preview' });
	await expect(section.getByRole('columnheader', { name: /id/ })).toContainText('Int32');
	await expect(section.getByRole('columnheader', { name: /name/ })).toContainText('Utf8');
	await expect(section.getByRole('cell', { name: 'alpha' })).toBeVisible();
	await expect(section.getByRole('cell', { name: 'gamma' })).toBeVisible();
});

test('blob cells render the honest size chip, never raw bytes (goal cond 5)', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'preview' }).click();
	const section = page.getByRole('region', { name: 'Preview' });
	// Bytes are shown by their size alone.
	await expect(section.getByText('<blob 2 KiB>')).toBeVisible();
	await expect(section.getByText('<blob 512 B>')).toBeVisible();
});

test('a picture is offered from a binary column and from a Lance blob column, not from a plain struct', async ({
	page,
}) => {
	const struct = (name: string, metadata?: Record<string, string>) => ({
		name,
		nullable: true,
		type: {
			type: 'struct',
			fields: [{ name: 'data', nullable: true, type: { type: 'large_binary' } }],
		},
		metadata,
	});
	await seed(page, {
		[`POST /v1/table/${TABLE}/describe`]: {
			version: 1,
			schema: {
				fields: [
					{ name: 'thumbnail', type: { type: 'binary' }, nullable: true },
					struct('film', {
						'ARROW:extension:name': 'lance.blob.v2',
						'ARROW:extension:metadata': '',
					}),
					struct('caption'),
				],
			},
		},
	});
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByLabel('Blob column').click();
	await expect(page.getByRole('option')).toHaveText(['thumbnail', 'film']);
});

test('a changed row limit reloads with the new budget', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'preview' }).click();
	const section = page.getByRole('region', { name: 'Preview' });
	await expect.poll(() => queryBody).toEqual({ k: 50, vector: {} });
	await section.getByLabel('Preview row limit').fill('5');
	await section.getByRole('button', { name: 'Load' }).click();
	await expect.poll(() => queryBody).toEqual({ k: 5, vector: {} });
});

test('a table with large rows is read again with the rows that fit, and any other refusal gives the catalog’s reason', async ({
	page,
}) => {
	await page.clock.install();
	const refusal = (detail: string, members: Record<string, unknown> = {}) => ({
		type: 'https://lance.org/problems/invalidinputerror',
		title: 'InvalidInputError',
		status: 400,
		code: 13,
		detail,
		error: detail,
		...members,
	});
	const asked: number[] = [];
	await page.route('**/api/catalog/v1/table/*/query', (route) => {
		const { k } = route.request().postDataJSON() as { k: number };
		asked.push(k);
		if (k === 7) return json(route, refusal('the filter names no column'), 400);
		if (k === 8) return json(route, { detail: 'unavailable' }, 503);
		return k > 3
			? json(route, refusal(`k = ${k} rows are too many`, { rows_that_fit: 3 }), 400)
			: route.fallback();
	});
	await page.goto('/projects/acme/tables/db1%24t?tab=preview');
	const section = page.getByRole('region', { name: 'Preview' });
	await expect(section.getByRole('cell', { name: 'gamma' })).toBeVisible();
	await expect(section.getByTestId('preview-fitted')).toHaveText(
		'This table’s rows are large: only 3 rows fit in one answer.',
	);
	expect(asked).toEqual([50, 3]);

	const limit = section.getByLabel('Preview row limit');
	await limit.fill('7');
	await section.getByRole('button', { name: 'Load' }).click();
	await expect(section.getByText('the filter names no column')).toBeVisible();
	await expect(section.getByText('did not answer')).toHaveCount(0);
	await limit.fill('8');
	await section.getByRole('button', { name: 'Load' }).click();
	const failed = section.getByTestId('read-failed');
	await expect(failed).toContainText(
		'The rows could not be read: the catalog is unavailable (HTTP 503).',
	);
	// It stands while the rows are asked for again, so each wait is longer than the one before.
	await page.clock.fastForward('00:02');
	await expect.poll(() => asked).toEqual([50, 3, 7, 8, 8]);
	await page.clock.fastForward('00:02');
	await page.clock.fastForward('00:02');
	await expect.poll(() => asked).toEqual([50, 3, 7, 8, 8, 8]);
	await expect(failed).toBeVisible();
});

test('an empty table states the honest empty message', async ({ page }) => {
	queryResponse = emptyFixture();
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'preview' }).click();
	await expect(
		page.getByText('No rows — the table is empty at its current version.'),
	).toBeVisible();
});

test('a 403 preview renders the reader-denied state (never an empty grid)', async ({ page }) => {
	// Playwright asks the route added last first, so this one replaces the one in `beforeEach`.
	await page.route('**/api/catalog/v1/table/*/query', (route) =>
		json(route, { detail: 'forbidden' }, 403),
	);
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'preview' }).click();
	await expect(
		page.getByText("You don't have read access to this table's data (can_read_data)."),
	).toBeVisible();
});

test('a non-Arrow body surfaces the parse-drift error instead of lying', async ({ page }) => {
	await page.route('**/api/catalog/v1/table/*/query', (route) =>
		route.fulfill({
			status: 200,
			contentType: 'application/vnd.apache.arrow.file',
			body: Buffer.from('this is not arrow'),
		}),
	);
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'preview' }).click();
	await expect(
		page.getByRole('status').filter({ hasText: /preview response is not readable Arrow IPC/ }),
	).toBeVisible();
});

test('a version or tag and a choice of columns are asked of the catalog and kept in the address', async ({
	page,
}) => {
	const field = (name: string, type: string) => ({ name, type: { type }, nullable: true });
	await seed(page, {
		[`POST /v1/table/${TABLE}/describe`]: {
			version: 3,
			schema: { fields: [field('id', 'int32'), field('name', 'utf8'), field('payload', 'binary')] },
		},
		[`POST /v1/table/${TABLE}/tags/list`]: {
			tags: { vetted: { version: 2 }, trial: { version: 5, branch: 'exp' } },
		},
		[`GET /management/v1/table/${TABLE}/history`]: {
			table: 'db1$t',
			versions: [3, 2, 1].map((version) => ({
				version,
				timestamp: `2023-11-14T22:1${version}:00Z`,
				operation: 'Append',
			})),
		},
	});
	await page.route(/\/api\/catalog\/v1\/table\/[^/]+\/describe/, (route) => {
		const asked = route.request().postDataJSON() as { version?: number } | null;
		return asked?.version === 1
			? json(route, { detail: 'the store is slow' }, 503)
			: route.fallback();
	});
	// The door reads main alone, and here it also refuses one column.
	await page.route('**/api/catalog/v1/table/*/query', async (route) => {
		const asked = route.request().postDataJSON() as {
			branch?: string;
			columns?: { column_names: string[] };
		};
		queryBody = asked;
		if (asked.branch) return json(route, { detail: 'query_table reads main only' }, 406);
		if (asked.columns?.column_names.includes('name'))
			return json(route, { detail: 'dex~e2e may not read column name' }, 403);
		return route.fallback();
	});
	await page.goto('/projects/acme/tables/db1%24t?tab=preview');
	const section = page.getByRole('region', { name: 'Preview' });
	await expect(section.getByRole('cell', { name: 'alpha' })).toBeVisible();
	const pick = async (option: string) => {
		await section.getByLabel('Version', { exact: true }).click();
		await page.getByRole('option', { name: option, exact: true }).click();
	};

	await pick('v2 · vetted');
	await expect.poll(() => queryBody).toEqual({ k: 50, vector: {}, version: 2 });
	await section.getByRole('button', { name: 'Columns: all 3' }).click();
	await page.getByRole('checkbox', { name: 'name' }).click();
	const chosen = { k: 50, vector: {}, version: 2, columns: { column_names: ['id', 'payload'] } };
	await expect.poll(() => queryBody).toEqual(chosen);
	await expect(page).toHaveURL(/tab=preview&version=2&column=id&column=payload$/);

	// The address alone brings the same rows back.
	queryBody = null;
	await page.reload();
	await expect.poll(() => queryBody).toEqual(chosen);
	await expect(section.getByRole('cell', { name: 'alpha' })).toBeVisible();

	// A refused column is answered in the catalog's words, with the choice still there to change.
	await section.getByRole('button', { name: 'Columns: 2 of 3' }).click();
	await page.getByRole('checkbox', { name: 'name' }).click();
	await page.getByRole('checkbox', { name: 'id' }).click();
	await expect(section.getByText('dex~e2e may not read column name')).toBeVisible();
	await page.getByRole('button', { name: 'All columns' }).click();
	await page.keyboard.press('Escape');
	await expect(section.getByRole('cell', { name: 'alpha' })).toBeVisible();

	// A tag on a branch is asked for on that branch.
	await pick('v5 @ exp · trial');
	await expect.poll(() => queryBody).toEqual({ k: 50, vector: {}, version: 5, branch: 'exp' });
	await expect(section.getByText('query_table reads main only')).toBeVisible();
	await pick('Latest');
	await expect.poll(() => queryBody).toEqual({ k: 50, vector: {} });
	await expect(page).toHaveURL(/\?tab=preview$/);

	// Columns that could not be read are said, and the latest version's are not shown for them.
	await pick('v1');
	await expect(
		section.getByText(/columns of v1 could not be read.*the catalog is unavailable/),
	).toBeVisible();
	await expect(section.getByRole('button', { name: 'Columns: all', exact: true })).toBeDisabled();

	await seed(page, {
		[`GET /management/v1/table/${TABLE}/history`]: { status: 403, body: { detail: 'refused' } },
	});
	await page.reload();
	await expect(section.getByText(/versions could not be listed.*not visible to you/)).toBeVisible();
	await pick('v2 · vetted');
	await expect(section.getByRole('button', { name: 'Columns: all 3' })).toBeVisible();
});
