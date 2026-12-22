import { expect, test, type Page } from '@playwright/test';
import { Int32, Table, Utf8, tableToIPC, vectorFromArray } from 'apache-arrow';
import { mockMe, signIn, TOKEN } from './session';
import { cellUnder } from '../table-cell';
import { MOCK_CATALOG } from './ports';

// The way from a row in the list of tables, through its drawer, to the table's Preview tab.

const TABLE = 'bronze%24events';
const ABSENT = { status: 404, body: { detail: 'none' } };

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
	await seed(page, {
		...DETAIL_ROUTES,
		'GET /management/v1/tables': { tables: ['bronze$events'] },
	});
});

test('the drawer Preview action lands on the detail preview tab with rows', async ({ page }) => {
	await page.goto('/projects/acme?tab=tables');
	// The cell with the labels holds no link.
	await (
		await cellUnder(page, page.getByRole('link', { name: 'events', exact: true }), 'labels')
	).click();
	const drawer = page.getByRole('dialog');
	await expect(drawer.getByRole('link', { name: 'Preview' })).toHaveAttribute(
		'href',
		'/projects/acme/tables/bronze%24events?tab=preview',
	);
	await drawer.getByRole('link', { name: 'Preview' }).click();
	await expect(page.getByRole('tab', { name: 'preview' })).toHaveAttribute('aria-selected', 'true');
	const section = page.getByRole('region', { name: 'Preview' });
	await expect(section.getByRole('cell', { name: 'alpha' })).toBeVisible();
	await expect(section.getByRole('cell', { name: 'beta' })).toBeVisible();
});
