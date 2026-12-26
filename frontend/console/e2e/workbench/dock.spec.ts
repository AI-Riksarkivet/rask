import { expect, test, type Locator, type Page, type Route } from '@playwright/test';
import { tablesDoor } from '../mock-tables';
import { warehouse } from '../warehouse';

// The workbench's dock, with sign-in off, on a layout that the browser stored: the Tables and the Events panel side by side. The reads are answered with `page.route`, because without a bearer the state in the mock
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
				time: '2023-11-11T10:00:00Z',
				data: {
					eventType: 'COMPLETE',
					eventTime: '2023-11-11T10:00:00+00:00',
					run: {
						runId: '0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a10',
						facets: { rask_lance: { operation: 'insert', version: 3, ref: 'try' } },
					},
					job: { namespace: 'pipelines', name: 'bronze.ingest' },
					outputs: [
						{
							namespace: 'lance-namespace://localhost/api/catalog',
							name: 'db1$t',
							facets: { rask_lance: { tableUuid: '9e6d2c71-4f08-4b3a-a5e1-2d7c9b0f6e43' } },
						},
					],
				},
			},
		},
	],
	cursor: 1,
	reset: false,
};
/** What the Events panel says of it. */
const SAID = 'Someone added rows to db1 › t on the branch try';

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

/** Where the browser keeps the workbench with sign-in off. */
const KEY = 'rask-workbench:local';

test.beforeEach(async ({ context }) => {
	await context.addInitScript((key) => {
		const side = (tab: string) => ({ tabs: [tab], activeTabIndex: 0 });
		const root = {
			direction: 'horizontal',
			views: [side('tables'), side('events')],
			splitPoints: [0.5],
		};
		if (localStorage.getItem(key) === null)
			localStorage.setItem(key, JSON.stringify({ layout: { root } }));
	}, KEY);
});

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
	await expect(page.getByText(SAID)).toBeVisible();
	return reads;
}

test('a layout stored with other panels than the first one’s is shown as it was, with their data', async ({
	page,
}) => {
	await open(page);
	await expect(page.getByRole('tablist')).toHaveCount(2);
	await expect(tab(page, 'Tables')).toBeVisible();
	await expect(tab(page, 'Events')).toBeVisible();
	await expect(page.getByText('11 Nov 2023, 10:00', { exact: true })).toBeVisible();
	await expect(page.getByRole('link', { name: 'db1 › t', exact: true })).toHaveAttribute(
		'href',
		'/workbench?table=db1%24t',
	);
});

test('a stored layout that cannot be read is said, and nothing is written over it until the reader resets it', async ({
	page,
}) => {
	const unreadable = page.getByText('Your saved layout could not be read');
	const stored = JSON.stringify({ layout: { root: { tabs: ['gone'], activeTabIndex: 0 } } });
	const kept = () => page.evaluate((key) => localStorage.getItem(key), KEY);
	await open(page);
	await page.evaluate(([key, value]) => localStorage.setItem(key!, value!), [KEY, stored]);
	await page.reload();
	await expect(unreadable).toBeVisible();

	// Leaving the page writes a change at once, where changes are saved.
	await page.getByRole('button', { name: 'Close Versions' }).click();
	await expect(tab(page, 'Versions')).toHaveCount(0);
	await page.reload();
	await expect(unreadable).toBeVisible();
	await expect(tab(page, 'Versions')).toBeVisible();
	expect(await kept()).toBe(stored);

	await page.getByRole('button', { name: 'Reset layout' }).click();
	await expect(unreadable).toHaveCount(0);
	await page.getByRole('button', { name: 'Close Versions' }).click();
	await expect(tab(page, 'Versions')).toHaveCount(0);
	await page.reload();
	await expect(tab(page, 'Rows')).toBeVisible();
	await expect(unreadable).toHaveCount(0);
	await expect(tab(page, 'Versions')).toHaveCount(0);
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
	await expect(page.getByRole('tabpanel', { name: /^Events/ })).toContainText(SAID);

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
	await expect(page.getByText(SAID)).toBeVisible();
	await tab(page, 'Tables').click();
	await expect(page.getByRole('link', { name: leaf(TABLES[1]), exact: true })).toBeVisible();
});

test('the tables panel lists the first tables, each of which goes on the bench, says there may be more, and searches the rest', async ({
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
				warehouse('acme-wh', { bucket: 'a' }),
				warehouse('globex-wh', { project: 'globex', bucket: 'g' }),
			],
		}),
	);
	await answerReads(page);
	// A table's id starts with its warehouse, which names its project.
	const many = Array.from({ length: 130 }, (_, i) => `acme-wh$db1$t${String(i).padStart(3, '0')}`);
	const asked: URLSearchParams[] = [];
	let answer = (): void => {};
	const held = new Promise<void>((resolve) => (answer = resolve));
	await page.route(TABLES_READ, async (route) => {
		const { searchParams } = new URL(route.request().url());
		// The field that names the table asks for fewer.
		if (searchParams.get('limit') === '100') asked.push(searchParams);
		if (searchParams.get('q') === 'DB2') await held;
		return foundTables(route, [...many, 'globex-wh$db2$u']);
	});
	await page.goto('/workbench');
	await expect(page.getByRole('link', { name: 't000', exact: true })).toHaveAttribute(
		'href',
		'/workbench?table=acme-wh%24db1%24t000',
	);
	const more = page.getByTestId('tables-more');
	await expect(more).toContainText('The list stops at 100 tables, in name order.');
	// Five pages of 20, and nothing after the hundredth table.
	expect(asked).toHaveLength(5);

	const searched = page.waitForRequest((request) => request.url().includes('q=DB2'));
	await page.getByPlaceholder('Search tables…').fill('DB2');
	await searched;
	// The tables of before stay until the search is answered, and how many there are is still not known.
	await expect(more).toBeVisible();
	await expect(page.getByTestId('list-count')).toHaveCount(0);
	answer();
	await expect(page.getByRole('link', { name: 'u', exact: true })).toHaveAttribute(
		'href',
		'/workbench?table=globex-wh%24db2%24u',
	);
	await expect(more).toHaveCount(0);
	await page.getByPlaceholder('Search tables…').fill('nothing');
	await expect(page.getByText('No table you can see has “nothing” in its name.')).toBeVisible();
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
