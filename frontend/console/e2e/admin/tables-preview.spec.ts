import { expect, test, type Page, type Route } from '@playwright/test';
import { Binary, Int32, Table, Utf8, tableToIPC, vectorFromArray } from 'apache-arrow';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';

// Hermetic PREVIEW-tab coverage (goal cond 5): the tab posts a spec `QueryTable` ({"k": N, "vector": {}})
// to the catalog's /v1/table/{id}/query and parses the Arrow-IPC FILE response with apache-arrow.
// The fixture bytes here are REAL Arrow (built with the same library), so the parse path — schema
// extraction, typed headers, BigInt/blob cells — is exercised, not mocked around.
//
// The query route answers Arrow bytes to a browser POST this file intercepts. The detail aggregate
// the tab hangs off is a `query` over six catalog reads, which are seeded on the mock catalog.

const json = (route: Route, body: unknown, status = 200) =>
	route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

const TABLE = 'db1%24t';
const ABSENT = { status: 404, body: { detail: 'none' } };

/** describe gates the page; every other part is genuinely absent here (404 → null). */
const DETAIL_ROUTES: Record<string, unknown> = {
	[`POST /v1/table/${TABLE}/describe`]: {
		version: 1,
		schema: { fields: [{ name: 'id', type: 'int32', nullable: false }] },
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

// Three rows: an int column, a string column, and a binary (blob) column whose cells must render
// as the honest "<blob 2 KiB>" size badge, never inline bytes.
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
	await page.route('**/api/datasets/**/producers', (route) => json(route, { producers: [] }));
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
	// the catalog door contract: the browser sends ONLY the row budget
	await expect.poll(() => queryBody).toEqual({ k: 50, vector: {} });
	const section = page.getByRole('region', { name: 'Preview' });
	// typed headers: column name + its Arrow type from the parsed schema
	await expect(section.getByRole('columnheader', { name: /id/ })).toContainText('Int32');
	await expect(section.getByRole('columnheader', { name: /name/ })).toContainText('Utf8');
	// plain cells render values; the string column arrives verbatim
	await expect(section.getByRole('cell', { name: 'alpha' })).toBeVisible();
	await expect(section.getByRole('cell', { name: 'gamma' })).toBeVisible();
});

test('blob cells render the honest size chip, never raw bytes (goal cond 5)', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'preview' }).click();
	const section = page.getByRole('region', { name: 'Preview' });
	// 2048 B → 2 KiB, 512 B → 512 B: binary units under their binary names; the bytes stay opaque
	await expect(section.getByText('<blob 2 KiB>')).toBeVisible();
	await expect(section.getByText('<blob 512 B>')).toBeVisible();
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

test('an empty table states the honest empty message', async ({ page }) => {
	queryResponse = emptyFixture();
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'preview' }).click();
	await expect(
		page.getByText('No rows — the table is empty at its current version.'),
	).toBeVisible();
});

test('a 403 preview renders the reader-denied state (never an empty grid)', async ({ page }) => {
	// A later page.route wins over the beforeEach one — deny like the catalog's can_read_data gate.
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

test('?tab=preview deep-links straight onto the tab', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t?tab=preview');
	await expect(page.getByRole('tab', { name: 'preview' })).toHaveAttribute('aria-selected', 'true');
	await expect.poll(() => queryBody).toEqual({ k: 50, vector: {} });
});
