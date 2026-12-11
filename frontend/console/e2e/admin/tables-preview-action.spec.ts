import { expect, test, type Page } from '@playwright/test';
import { Int32, Table, Utf8, tableToIPC, vectorFromArray } from 'apache-arrow';
import { mockMe, signIn, TOKEN } from './session';
import { cellUnder } from '../table-cell';
import { MOCK_CATALOG } from './ports';

// The R18 table-previewer entry point: a registry ROW's drawer carries a Preview action that
// deep-links onto the detail pane's preview tab (?tab=preview), which reads the catalog's query door
// — first-N rows parsed from real Arrow bytes onto the shared data-table. The tab
// itself is covered by tables-preview.spec.ts; this asserts the path from a row to it.
//
// The registry list and the detail aggregate are data functions in `*.api.ts`, so they are seeded on
// the mock catalog; the Arrow query is intercepted per spec.

const TABLE = 'bronze%24events';
const ABSENT = { status: 404, body: { detail: 'none' } };

const DETAIL_ROUTES: Record<string, unknown> = {
	[`POST /v1/table/${TABLE}/describe`]: {
		version: 1,
		schema: { fields: [{ name: 'id', type: 'int32', nullable: false }] },
	},
	[`POST /v1/table/${TABLE}/stats`]: ABSENT,
	[`POST /v1/table/${TABLE}/version/list`]: ABSENT,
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
		id: vectorFromArray([1, 2], new Int32()),
		name: vectorFromArray(['alpha', 'beta'], new Utf8()),
	});
	return Buffer.from(tableToIPC(table, 'file'));
}

let token: string;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await page.route('**/api/catalog/v1/table/*/query', (route) =>
		route.fulfill({
			status: 200,
			contentType: 'application/vnd.apache.arrow.file',
			body: arrowFixture(),
		}),
	);
	await seed(page, { ...DETAIL_ROUTES, 'GET /v1/table': { tables: ['bronze$events'] } });
});

test('the drawer Preview action lands on the detail preview tab with rows', async ({ page }) => {
	await page.goto('/projects/acme?tab=tables');
	// open the row drawer via the labels cell (the id/namespace cells are links of their own)
	await (
		await cellUnder(page, page.getByRole('link', { name: 'events', exact: true }), 'labels')
	).click();
	const drawer = page.getByRole('dialog');
	await expect(drawer.getByRole('link', { name: 'Preview' })).toHaveAttribute(
		'href',
		'/projects/acme/tables/bronze%24events?tab=preview',
	);
	await drawer.getByRole('link', { name: 'Preview' }).click();
	// the deep link selects the preview tab, and the existing query machinery renders the rows
	await expect(page.getByRole('tab', { name: 'preview' })).toHaveAttribute('aria-selected', 'true');
	const section = page.locator('section', { hasText: 'Preview' });
	await expect(section.getByRole('cell', { name: 'alpha' })).toBeVisible();
	await expect(section.getByRole('cell', { name: 'beta' })).toBeVisible();
});
