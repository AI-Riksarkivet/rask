import { expect, test, type Locator, type Page, type Route } from '@playwright/test';
import { tablesDoor } from '../mock-tables';

// The workbench, with sign-in off. The reads are answered with `page.route`, because without a bearer the state in the mock
// catalog is shared with `catalog/shell-responsive.spec.ts`.

const TABLES = ['db1$t', 'db1$u'];
/** The table's own name, as the Tables panel shows it. */
const leaf = (id: string | undefined): string => (id ?? '').slice((id ?? '').lastIndexOf('$') + 1);
/** A page of the commit feed with one commit. */
const EVENTS = {
	events: [
		{
			seq: 1,
			event: {
				specversion: '1.0',
				datacontenttype: 'application/json',
				id: '0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a10@COMPLETE',
				source: 'urn:rask:catalog',
				type: 'rask.lineage.run.complete.v1',
				subject: 'table:9e6d2c71-4f08-4b3a-a5e1-2d7c9b0f6e43',
				time: '2026-11-11T10:00:00Z',
				data: {
					eventType: 'COMPLETE',
					eventTime: '2026-11-11T10:00:00+00:00',
					run: { runId: '0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a10', facets: {} },
					job: { namespace: 'pipelines', name: 'bronze.ingest' },
					outputs: [{ namespace: 'lance-namespace://localhost/api/catalog', name: 'db1$t' }],
				},
			},
		},
	],
	cursor: 1,
	reset: false,
};

test.use({ timezoneId: 'UTC' });

const json = (route: Route, body: unknown) =>
	route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });

const TABLES_READ = '**/api/catalog/management/v1/tables?*';
/** Answers a read of tables as the catalog does, from the estate's `tables`. */
async function foundTables(route: Route, tables: string[]): Promise<void> {
	await json(route, await tablesDoor(new URL(route.request().url()), { tables }).json());
}

/** Answers the list of tables and the commit feed, until `hold` is called. */
async function answerReads(page: Page): Promise<{ hold: () => void }> {
	let held = false;
	const answer = (body: unknown) => (route: Route) =>
		held ? new Promise<void>(() => {}) : json(route, body);
	await page.route(TABLES_READ, (route) =>
		held ? new Promise<void>(() => {}) : foundTables(route, TABLES),
	);
	await page.route('**/api/catalog/management/v1/commit-events?*', answer(EVENTS));
	return { hold: () => (held = true) };
}

const tab = (page: Page, title: string) => page.getByRole('tab', { name: new RegExp(`^${title}`) });

/** The titles of a tab list's tabs. The list names them in `aria-owns`; they are not inside it in the DOM. */
const ownedTabs = (list: Locator): Promise<string[]> =>
	list.evaluate((el) =>
		(el.getAttribute('aria-owns') ?? '')
			.split(/\s+/)
			.filter(Boolean)
			.map((id) => document.getElementById(id)?.textContent?.trim() ?? ''),
	);

/** The tabs of the tab list that has the focus; empty when none has it. */
const focusedListOwns = (page: Page): Promise<string[]> =>
	page.evaluate(() => {
		const el = document.activeElement;
		if (el?.getAttribute('role') !== 'tablist') return [];
		return (el.getAttribute('aria-owns') ?? '')
			.split(/\s+/)
			.filter(Boolean)
			.map((id) => document.getElementById(id)?.textContent?.trim() ?? '');
	});

async function open(page: Page): Promise<{ hold: () => void }> {
	const reads = await answerReads(page);
	await page.goto('/workbench');
	await expect(page.getByRole('link', { name: leaf(TABLES[0]), exact: true })).toBeVisible();
	await expect(page.getByText('bronze.ingest')).toBeVisible();
	return reads;
}

test('both panels render their data, side by side', async ({ page }) => {
	await open(page);
	await expect(page.getByRole('tablist')).toHaveCount(2);
	await expect(tab(page, 'Tables')).toBeVisible();
	await expect(tab(page, 'Events')).toBeVisible();
	await expect(page.getByText('2026-11-11 10:00:00 UTC', { exact: true })).toBeVisible();
});

test('a closed panel is offered by the panel picker and opens again', async ({ page }) => {
	await open(page);
	await page.getByRole('button', { name: 'Close Events' }).click();
	await expect(tab(page, 'Events')).toHaveCount(0);
	await expect(page.getByText('bronze.ingest')).toHaveCount(0);

	await page.getByRole('button', { name: 'Open a panel' }).click();
	await page.getByRole('menuitem', { name: 'Events' }).click();
	await expect(tab(page, 'Events')).toBeVisible();
	await expect(page.getByText('bronze.ingest')).toBeVisible();
});

test('a panel maximizes over the dock and restores to where it was', async ({ page }) => {
	await open(page);
	await page.getByRole('button', { name: 'Maximize Tables' }).click();
	await expect(page.getByRole('tablist')).toHaveCount(0);
	await expect(page.getByRole('link', { name: leaf(TABLES[0]), exact: true })).toBeVisible();
	await expect(page.getByText('bronze.ingest')).toHaveCount(0);

	await page.getByRole('button', { name: 'Restore' }).click();
	await expect(page.getByRole('tablist')).toHaveCount(2);
	await expect(page.getByText('bronze.ingest')).toBeVisible();
});

test('a popped-out panel opens styled in its own window, and comes back when it closes', async ({
	page,
	context,
}) => {
	// No `page.route` here: with one, Playwright 1.65 holds back the stylesheets of a window opened as `about:blank`, which
	// would then look unstyled.
	const refused: string[] = [];
	const watch = (m: { text: () => string }) => {
		if (/Content Security Policy/i.test(m.text())) refused.push(m.text());
	};
	page.on('console', watch);
	await page.goto('/workbench');
	await expect(tab(page, 'Events')).toBeVisible();

	const [popout] = await Promise.all([
		context.waitForEvent('page'),
		page.getByRole('button', { name: 'Pop out Events' }).click(),
	]);
	popout.on('console', watch);
	await expect(popout).toHaveTitle('Events');
	await expect(tab(page, 'Events')).toHaveCount(0);
	// The new window has the stylesheets of horizon-layout and of Tailwind.
	const frame = popout.locator('.horizon-layout__popout');
	await expect(frame).toHaveCSS('display', 'flex');
	await expect(frame).toHaveCSS('flex-direction', 'column');
	await expect(frame.locator('[data-slot="events-panel"]')).toHaveCSS('overflow-y', 'auto');

	await popout.close();
	await expect(tab(page, 'Events')).toBeVisible();
	expect(refused).toEqual([]);
});

test('popped-out windows stay open when the dock is left empty, and their panels come back', async ({
	page,
	context,
}) => {
	// No `page.route`, as in the test above.
	await page.goto('/workbench');
	await expect(tab(page, 'Events')).toBeVisible();
	const popOut = async (title: string) => {
		const [window] = await Promise.all([
			context.waitForEvent('page'),
			page.getByRole('button', { name: `Pop out ${title}` }).click(),
		]);
		await expect(window).toHaveTitle(title);
		return window;
	};
	const events = await popOut('Events');
	const tables = await popOut('Tables');
	await expect(page.getByText('Every open panel is in its own window.')).toBeVisible();
	expect(events.isClosed()).toBe(false);
	expect(tables.isClosed()).toBe(false);

	await events.close();
	await tables.close();
	await expect(tab(page, 'Events')).toBeVisible();
	await expect(tab(page, 'Tables')).toBeVisible();
});

test('closing the last docked panel leaves a popped-out window open', async ({ page, context }) => {
	await page.goto('/workbench');
	await expect(tab(page, 'Events')).toBeVisible();
	const [events] = await Promise.all([
		context.waitForEvent('page'),
		page.getByRole('button', { name: 'Pop out Events' }).click(),
	]);
	await expect(events).toHaveTitle('Events');
	await page.getByRole('button', { name: 'Close Tables' }).click();
	await expect(tab(page, 'Tables')).toHaveCount(0);
	expect(events.isClosed()).toBe(false);

	await events.close();
	await expect(tab(page, 'Events')).toBeVisible();
});

test('the keyboard alone moves a tab between groups, splits it out again and resizes the split', async ({
	page,
}) => {
	await open(page);
	const lists = page.getByRole('tablist');

	// Ctrl+Left moves the Events tab into the group on its left. The focus must follow it, because its old group is gone.
	await lists.nth(1).focus();
	await page.keyboard.press('Control+ArrowLeft');
	await expect(lists).toHaveCount(1);
	await expect.poll(() => ownedTabs(lists.first())).toHaveLength(2);
	await expect.poll(() => focusedListOwns(page)).toContain('Events');
	await expect(page.getByRole('tab', { name: /^Events/, selected: true })).toBeVisible();
	await expect(page.getByRole('tabpanel', { name: /^Events/ })).toContainText('bronze.ingest');

	// Alt+Right gives the active tab a pane of its own again.
	await page.keyboard.press('Alt+ArrowRight');
	await expect(lists).toHaveCount(2);
	await expect.poll(() => ownedTabs(lists.nth(1))).toEqual(['Events']);
	await expect.poll(() => focusedListOwns(page)).toEqual(['Events']);

	const resizer = page.getByRole('separator', { name: 'Resize pane 1' });
	await expect(resizer).toHaveAttribute('aria-valuenow', '50');
	await resizer.focus();
	await page.keyboard.press('ArrowRight');
	await page.keyboard.press('ArrowRight');
	await expect(resizer).toHaveAttribute('aria-valuenow', '52');
});

test("a panel's data is there again after its tab was switched away and back", async ({ page }) => {
	await page.clock.install();
	const reads = await open(page);
	await page.getByRole('button', { name: 'Close Events' }).click();
	await page.getByRole('button', { name: 'Open a panel' }).click();
	await page.getByRole('menuitem', { name: 'Events' }).click();

	// From here on no read is answered, so the panels must show what they read before. A finished read is reused for 1 s, so
	// the test moves the clock past that.
	reads.hold();
	await page.clock.runFor(1_100);
	await tab(page, 'Tables').click();
	await expect(page.getByRole('link', { name: leaf(TABLES[0]), exact: true })).toBeVisible();
	await tab(page, 'Events').click();
	await expect(page.getByText('bronze.ingest')).toBeVisible();
	await tab(page, 'Tables').click();
	await expect(page.getByRole('link', { name: leaf(TABLES[1]), exact: true })).toBeVisible();
});

test('the tables panel lists the first tables with their projects, says there may be more, and searches the rest', async ({
	page,
}) => {
	await page.route('**/api/catalog/management/v1/projects', (route) =>
		json(route, {
			projects: [
				{
					project: 'acme',
					warehouses: [{ id: 'acme-wh', bucket: 'a', status: 'active' }],
					admins: [],
				},
				{
					project: 'globex',
					warehouses: [{ id: 'globex-wh', bucket: 'g', status: 'active' }],
					admins: [],
				},
			],
		}),
	);
	await page.route('**/api/catalog/management/v1/warehouses', (route) =>
		json(route, {
			warehouses: [
				{
					id: 'acme-wh',
					project: 'acme',
					bucket: 'a',
					root_uri: 's3://a',
					status: 'active',
					created_at: '2026-07-01T00:00:00Z',
				},
				{
					id: 'globex-wh',
					project: 'globex',
					bucket: 'g',
					root_uri: 's3://g',
					status: 'active',
					created_at: '2026-07-01T00:00:00Z',
				},
			],
		}),
	);
	await answerReads(page);
	// A table's id starts with its warehouse, which names its project.
	const many = Array.from({ length: 130 }, (_, i) => `acme-wh$db1$t${String(i).padStart(3, '0')}`);
	const asked: URLSearchParams[] = [];
	await page.route(TABLES_READ, (route) => {
		asked.push(new URL(route.request().url()).searchParams);
		return foundTables(route, [...many, 'globex-wh$db2$u']);
	});
	await page.goto('/workbench');
	await expect(page.getByRole('link', { name: 't000', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme/tables/acme-wh%24db1%24t000',
	);
	await expect(page.getByTestId('tables-more')).toContainText('The first 100 tables by name.');
	// Five pages of 20, and nothing after the hundredth table.
	expect(asked).toHaveLength(5);

	await page.getByPlaceholder('Search tables…').fill('DB2');
	await expect(page.getByRole('link', { name: 'u', exact: true })).toHaveAttribute(
		'href',
		'/projects/globex/tables/globex-wh%24db2%24u',
	);
	await expect(page.getByTestId('tables-more')).toHaveCount(0);
	await page.getByPlaceholder('Search tables…').fill('nothing');
	await expect(page.getByText('No table you can see has “nothing” in its name.')).toBeVisible();
});

test('at phone width the views rail sits above the dock, which keeps the full width', async ({
	page,
}) => {
	await page.setViewportSize({ width: 390, height: 844 });
	await answerReads(page);
	await page.goto('/workbench');
	await expect(page.getByRole('link', { name: leaf(TABLES[0]), exact: true })).toBeVisible();
	const rail = await page.locator('aside').filter({ hasText: 'Views' }).boundingBox();
	const dock = await page.locator('.horizon-layout').first().boundingBox();
	if (!rail || !dock) throw new Error('the rail and the dock are both on the page');
	expect(dock.width).toBeGreaterThan(360);
	expect(dock.y).toBeGreaterThanOrEqual(rail.y + rail.height - 1);
});

test('a list inside a panel takes the panel’s width, not its page’s column and padding', async ({
	page,
}) => {
	await page.setViewportSize({ width: 1024, height: 800 });
	await open(page);
	const panel = page
		.getByRole('tabpanel')
		.filter({ has: page.getByRole('heading', { name: 'Tables' }) });
	const frame = await panel.boundingBox();
	const heading = await panel.getByRole('heading', { name: 'Tables' }).boundingBox();
	const card = await panel.locator('[data-slot="data-table-card"]').boundingBox();
	if (!frame || !heading || !card) throw new Error('the panel, its heading and its table render');
	// Less space around the list than on its own page.
	expect(heading.x - frame.x).toBeLessThanOrEqual(16);
	expect(heading.y - frame.y).toBeLessThanOrEqual(32);
	// A wide table scrolls inside its box.
	expect(card.x + card.width).toBeLessThanOrEqual(frame.x + frame.width + 1);
	// The workbench itself has the `h1`.
	await expect(panel.getByRole('heading', { name: 'Tables', level: 2 })).toBeVisible();
});
