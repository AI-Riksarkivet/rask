import { expect, test, type Page } from '@playwright/test';
import { Int32, Table, tableToIPC, vectorFromArray } from 'apache-arrow';
import { MOCK_CATALOG } from './ports';
import { signIn, TOKEN } from './session';
import { tableStats } from '../table-stats';

// The workbench of somebody signed in: one table from its three sides, and the layout, the named views and the last table
// that the browser keeps for each person.

const TABLE = 'db1%24t';

const tab = (page: Page, title: string) => page.getByRole('tab', { name: new RegExp(`^${title}`) });
const panel = (page: Page, title: string) =>
	page.getByRole('tabpanel', { name: new RegExp(`^${title}`) });

let token: string;

test.beforeEach(async ({ context }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
});

const lineage = (direction: 'upstream' | 'downstream', tables: unknown[], links: unknown[]) => ({
	table: 'db1$t',
	uuid: 'u-t',
	direction,
	depth: 20,
	tables,
	links,
	complete: true,
});

/** The table `db1$t`, with two versions and one source. */
async function seedTable(page: Page): Promise<void> {
	const routes = {
		'GET /management/v1/tables': { tables: ['db1$t', 'db1$u'] },
		[`POST /v1/table/${TABLE}/describe`]: {
			version: 2,
			location: 's3://lance-catalog/db1$t',
			schema: { fields: [{ name: 'id', type: { type: 'int32' }, nullable: false }] },
		},
		[`POST /v1/table/${TABLE}/stats`]: tableStats(2, 64),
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
				{ version: 2, timestamp: '2023-12-06T10:00:00Z', operation: 'Append', rows: 2 },
				{ version: 1, timestamp: '2023-12-05T10:00:00Z', operation: 'Overwrite', rows: 1 },
			],
		},
		[`GET /management/v1/table/${TABLE}/upstream`]: lineage(
			'upstream',
			[{ uuid: 'u-raw', name: 'db1$raw', standing: true, depth: 1, via_hidden: false }],
			[
				{
					input: 'u-raw',
					output: 'u-t',
					first_declared_at: '2023-12-06T10:00:00Z',
					commit: {
						version: 2,
						committed_at: '2023-12-06T10:00:00Z',
						job: 'clean',
						job_namespace: 'pipelines',
						author: 'dex~alice',
					},
				},
			],
		),
		[`GET /management/v1/table/${TABLE}/downstream`]: lineage('downstream', [], []),
		[`GET /management/v1/table/${TABLE}/provenance`]: {
			table: 'db1$t',
			uuid: 'u-t',
			version: 2,
			operation: 'insert',
			job: 'clean',
			committed_at: '2023-12-06T10:00:00Z',
			inputs: [{ uuid: 'u-raw', name: 'db1$raw', version: 5, standing: true }],
			complete: true,
		},
	};
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
}

test('the workbench shows one table’s rows, versions and lineage beside each other, and the version chosen is the one whose rows are shown', async ({
	page,
}) => {
	await seedTable(page);
	// Each version answers rows of its own.
	await page.route('**/api/catalog/v1/table/*/query', (route) => {
		const { version } = route.request().postDataJSON() as { version?: number };
		const rows = new Table({
			id: vectorFromArray(version === 1 ? [111] : [111, 222], new Int32()),
		});
		return route.fulfill({
			contentType: 'application/vnd.apache.arrow.file',
			body: Buffer.from(tableToIPC(rows, 'file')),
		});
	});
	await page.setViewportSize({ width: 1440, height: 1000 });
	await page.goto('/workbench');
	const [rows, versions, sources] = ['Rows', 'Versions', 'Lineage'].map((name) =>
		panel(page, name),
	);
	for (const side of [rows, versions, sources])
		await expect(side!).toHaveText('Choose a table above.');
	const [left, upper, lower] = await Promise.all(
		[rows, versions, sources].map((side) => side!.boundingBox()),
	);
	expect(left!.width).toBeGreaterThan(upper!.width);
	expect(upper!.x).toBeGreaterThanOrEqual(left!.x + left!.width);
	expect(lower!.x).toBeCloseTo(upper!.x, 0);
	expect(lower!.y).toBeGreaterThanOrEqual(upper!.y + upper!.height);

	await page.getByLabel('Table', { exact: true }).click();
	await page.keyboard.type('t');
	await page.getByRole('option', { name: 't db1', exact: true }).click();
	await expect(page).toHaveURL(/\/workbench\?table=db1%24t$/);
	await expect(rows!.getByRole('cell', { name: '222' })).toBeVisible();
	await expect(sources!.getByTestId('lineage-sentence')).toContainText(
		't is written from 1 table by the job clean',
	);

	// A table that a panel names goes on the bench too, at the version named.
	await expect(versions!.getByTestId('made-from').getByRole('link')).toHaveAttribute(
		'href',
		'/workbench?table=db1%24raw&version=5',
	);

	const older = versions!.getByRole('option', { name: /v1/ });
	await older.click();
	await expect(rows!.getByTestId('rows-version')).toContainText('Version 1 of 2.');
	await expect(rows!.getByRole('cell', { name: '222' })).toHaveCount(0);
	await expect(rows!.getByRole('cell', { name: '111' })).toBeVisible();
	// In a panel as narrow as this the version chosen stands under the list, and nothing is cut.
	const [list, one] = await Promise.all([
		versions!.getByTestId('version-list').boundingBox(),
		versions!.getByTestId('version-panel').boundingBox(),
	]);
	expect(one!.y).toBeGreaterThanOrEqual(list!.y + list!.height);
	expect(
		await versions!.getByTestId('versions').evaluate((el) => el.scrollWidth - el.clientWidth),
	).toBe(0);

	await rows!.getByRole('button', { name: 'Show the newest' }).click();
	await expect(rows!.getByRole('cell', { name: '222' })).toBeVisible();
	await expect(page).toHaveURL(/\/workbench\?table=db1%24t$/);

	// To its page and back; without a table in the address, the last one is on the bench.
	await page.getByRole('link', { name: 'Open its page' }).click();
	await expect(page.getByRole('heading', { level: 1 })).toHaveText('db1 › t');
	await expect(page.getByRole('link', { name: 'Open in the Workbench' })).toHaveAttribute(
		'href',
		'/workbench?table=db1%24t',
	);
	await page.goto('/workbench');
	await expect(page).toHaveURL(/\/workbench\?table=db1%24t$/);
	await expect(rows!.getByRole('cell', { name: '222' })).toBeVisible();
});

test('a panel in its own window opens its menus there, and the page follows its links', async ({
	page,
	context,
}) => {
	// No `page.route` here: with one, Playwright 1.65 holds back the stylesheets of a window opened as `about:blank`.
	await seedTable(page);
	await page.goto(`/workbench?table=${TABLE}`);
	await expect(tab(page, 'Rows')).toBeVisible();
	const [popout] = await Promise.all([
		context.waitForEvent('page'),
		page.getByRole('button', { name: 'Pop out Rows' }).click(),
	]);
	await popout.getByLabel('Version', { exact: true }).click();
	await popout.getByRole('option', { name: 'v1' }).click();
	await expect(popout.getByTestId('rows-version')).toContainText('Version 1 of 2.');
	await expect(page).toHaveURL(/version=1/);

	const [lineageOf] = await Promise.all([
		context.waitForEvent('page'),
		page.getByRole('button', { name: 'Pop out Lineage' }).click(),
	]);
	await lineageOf.getByRole('link', { name: 'raw' }).first().click();
	await expect(page).toHaveURL(/\/workbench\?table=db1%24raw$/);
	expect(lineageOf.isClosed()).toBe(false);
	await expect(lineageOf.getByRole('navigation', { name: 'Pages' })).toHaveCount(0);
});

test('a restore that is answered while another table goes on the bench leaves that table’s version as it is', async ({
	page,
}) => {
	await seedTable(page);
	let answer = (): void => {};
	const held = new Promise<void>((resolve) => (answer = resolve));
	await page.route('**/api/catalog/v1/table/*/restore', async (route) => {
		await held;
		await route.fulfill({ contentType: 'application/json', body: '{}' });
	});
	await page.goto('/workbench?table=db1%24u&version=1');
	await page.getByLabel('Table', { exact: true }).click();
	await page.keyboard.type('t');
	await page.getByRole('option', { name: 't db1', exact: true }).click();
	const versions = panel(page, 'Versions');
	await versions.getByRole('option', { name: /v1/ }).click();
	await versions.getByRole('button', { name: 'Restore', exact: true }).click();
	await page.getByRole('alertdialog').getByRole('button', { name: 'Restore v1' }).click();
	// The way back is held where the browser would draw it.
	await page.evaluate(() => {
		const start = document.startViewTransition.bind(document);
		document.startViewTransition = (draw) => {
			addEventListener('draw', () => start(draw), { once: true });
			return {} as ViewTransition;
		};
	});
	await page.goBack();
	answer();
	await expect(page.locator('[data-sonner-toast]')).toContainText('Restored v1');
	await page.evaluate(() => dispatchEvent(new Event('draw')));
	await expect(page.getByLabel('Table', { exact: true })).toHaveText('db1 › u');
	await expect(page).toHaveURL(/\/workbench\?table=db1%24u&version=1$/);
});

test('a rearranged layout survives a reload and its sign-in, even one right after the change', async ({
	page,
}) => {
	await page.goto('/workbench');
	await expect(tab(page, 'Lineage')).toBeVisible();
	await page.getByRole('button', { name: 'Close Lineage' }).click();
	await expect(tab(page, 'Lineage')).toHaveCount(0);
	// Saving waits a moment after a change, but leaving the page saves at once.
	await page.reload();
	await expect(tab(page, 'Rows')).toBeVisible();
	await expect(tab(page, 'Lineage')).toHaveCount(0);
});

test('a saved named view is applied from the sidebar', async ({ page }) => {
	await page.goto('/workbench');
	await expect(tab(page, 'Lineage')).toBeVisible();
	await page.getByRole('button', { name: 'New view' }).click();
	await page.getByLabel('View name').fill('Side by side');
	await page.getByLabel('View name').press('Enter');
	await expect(page.getByRole('button', { name: 'Side by side' })).toBeVisible();

	await page.getByRole('button', { name: 'Close Lineage' }).click();
	await expect(tab(page, 'Lineage')).toHaveCount(0);
	await page.getByRole('button', { name: 'Side by side' }).click();
	await expect(tab(page, 'Lineage')).toBeVisible();
	await expect(page.getByRole('tablist')).toHaveCount(3);
});
