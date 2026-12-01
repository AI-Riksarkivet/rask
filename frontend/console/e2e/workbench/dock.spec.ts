import { expect, test, type Locator, type Page, type Route } from '@playwright/test';

// The /workbench dock on the auth-off origin. Its two reads are answered in the browser (`page.route`)
// rather than by seeding the shared mock catalog, whose auth-off bucket another spec seeds.

const TABLES = ['db1$t', 'db1$u'];
/** A table as the registry names it: its path (ADR 0210). */
const shown = (id: string | undefined): string => (id ?? '').replaceAll('$', ' › ');
/** A page of the catalog's commit feed holding one run's announcement, as the catalog publishes it. */
const EVENTS = {
	events: [
		{
			seq: 1,
			event: {
				specversion: '1.0',
				datacontenttype: 'application/json',
				id: '0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a10@COMPLETE',
				source:
					'https://github.com/AI-Riksarkivet/rask/tree/main/services/catalog/src/catalog/core/lineage_emit.py',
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

/** Answer the registry and the commit feed; `hold` stops answering both, so what a panel shows after
 *  that comes from what was read before. */
async function answerReads(page: Page): Promise<{ hold: () => void }> {
	let held = false;
	const answer = (body: unknown) => (route: Route) =>
		held ? new Promise<void>(() => {}) : json(route, body);
	await page.route('**/api/catalog/v1/table', answer({ tables: TABLES }));
	await page.route('**/api/catalog/management/v1/commit-events?*', answer(EVENTS));
	return { hold: () => (held = true) };
}

const tab = (page: Page, title: string) => page.getByRole('tab', { name: new RegExp(`^${title}`) });

/** The titles of the tabs a tab list owns. A list owns its tabs through `aria-owns`, so they are not
 *  its DOM descendants and a locator scoped to the list finds none of them. */
const ownedTabs = (list: Locator): Promise<string[]> =>
	list.evaluate((el) =>
		(el.getAttribute('aria-owns') ?? '')
			.split(/\s+/)
			.filter(Boolean)
			.map((id) => document.getElementById(id)?.textContent?.trim() ?? ''),
	);

/** The titles of the tabs the focused tab list owns; empty when the focus is not on a tab list. */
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
	await expect(page.getByRole('link', { name: shown(TABLES[0]) })).toBeVisible();
	await expect(page.getByText('bronze.ingest')).toBeVisible();
	return reads;
}

test('both panels render their data, side by side', async ({ page }) => {
	await open(page);
	await expect(page.getByRole('tablist')).toHaveCount(2);
	await expect(tab(page, 'Tables')).toBeVisible();
	await expect(tab(page, 'Events')).toBeVisible();
	// A moment prints as every list of them prints it, in the reader's zone.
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
	await expect(page.getByRole('link', { name: shown(TABLES[0]) })).toBeVisible();
	await expect(page.getByText('bronze.ingest')).toHaveCount(0);

	await page.getByRole('button', { name: 'Restore' }).click();
	await expect(page.getByRole('tablist')).toHaveCount(2);
	await expect(page.getByText('bronze.ingest')).toBeVisible();
});

test('a popped-out panel opens styled in its own window, and comes back when it closes', async ({
	page,
	context,
}) => {
	// No routed reads here: with a route on the context, Playwright holds the stylesheet requests of
	// a window opened as `about:blank`, so the window would look unstyled for a reason the console
	// does not have. The Events panel renders whatever the mock catalog's commit feed answers.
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
	// Styled: the page's sheets reached the window: the library's popout frame lays out as a column,
	// and the panel's Tailwind utilities apply (`text-xs`), rather than the browser's defaults.
	const frame = popout.locator('.horizon-layout__popout');
	await expect(frame).toHaveCSS('display', 'flex');
	await expect(frame).toHaveCSS('flex-direction', 'column');
	await expect(frame.locator('.text-xs').first()).toHaveCSS('font-size', '12px');

	await popout.close();
	await expect(tab(page, 'Events')).toBeVisible();
	expect(refused).toEqual([]);
});

test('popped-out windows stay open when the dock is left empty, and their panels come back', async ({
	page,
	context,
}) => {
	// No routed reads, for the reason the test above gives.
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

	// Ctrl+Left moves the Events tab into the group on its left: one group of two tabs. The group the
	// keyboard was in is gone, so the keyboard goes with the tab, and the tab is the selected one.
	await lists.nth(1).focus();
	await page.keyboard.press('Control+ArrowLeft');
	await expect(lists).toHaveCount(1);
	await expect.poll(() => ownedTabs(lists.first())).toHaveLength(2);
	await expect.poll(() => focusedListOwns(page)).toContain('Events');
	await expect(page.getByRole('tab', { name: /^Events/, selected: true })).toBeVisible();
	await expect(page.getByRole('tabpanel', { name: /^Events/ })).toContainText('bronze.ingest');

	// Alt+Right splits the active tab (Events, the one just moved in) back out into a pane of its own,
	// pressed where the keyboard already is.
	await page.keyboard.press('Alt+ArrowRight');
	await expect(lists).toHaveCount(2);
	await expect.poll(() => ownedTabs(lists.nth(1))).toEqual(['Events']);
	await expect.poll(() => focusedListOwns(page)).toEqual(['Events']);

	// The resizer is a focusable separator (the window-splitter pattern): an arrow key moves it a step.
	const resizer = page.getByRole('separator', { name: 'Resize pane 1' });
	await expect(resizer).toHaveAttribute('aria-valuenow', '50');
	await resizer.focus();
	await page.keyboard.press('ArrowRight');
	await page.keyboard.press('ArrowRight');
	await expect(resizer).toHaveAttribute('aria-valuenow', '52');
});

test("a panel's data is there again after its tab was switched away and back", async ({ page }) => {
	const reads = await open(page);
	await page.getByRole('button', { name: 'Close Events' }).click();
	await page.getByRole('button', { name: 'Open a panel' }).click();
	await page.getByRole('menuitem', { name: 'Events' }).click();

	// From here no read is answered: what the panels show comes from what they read before. The wait
	// outlasts the 1 s in which a read settled is reused (`reads.svelte.ts`), so a remounted panel
	// that read again would get no answer.
	reads.hold();
	await page.waitForTimeout(1_100);
	await tab(page, 'Tables').click();
	await expect(page.getByRole('link', { name: shown(TABLES[0]) })).toBeVisible();
	await tab(page, 'Events').click();
	await expect(page.getByText('bronze.ingest')).toBeVisible();
	await tab(page, 'Tables').click();
	await expect(page.getByRole('link', { name: shown(TABLES[1]) })).toBeVisible();
});

test("the tables panel's project filter narrows the panel and keeps the reader on the workbench", async ({
	page,
}) => {
	// The filter offers the projects the catalog lists for the caller.
	await page.route('**/api/catalog/management/v1/projects', (route) =>
		json(route, { projects: [{ project: 'acme' }, { project: 'globex' }] }),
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
	// Each table's project is its warehouse's, the first segment of its id.
	await page.route('**/api/catalog/v1/table', (route) =>
		json(route, { tables: ['acme-wh$db1$t', 'globex-wh$db2$u'] }),
	);
	await page.goto('/workbench');
	await expect(page.getByRole('link', { name: 'globex-wh › db2 › u' })).toBeVisible();

	await page.getByLabel('Project filter').click();
	await page.getByRole('option', { name: 'acme' }).click();
	await expect(page.getByRole('link', { name: 'acme-wh › db1 › t' })).toBeVisible();
	await expect(page.getByRole('link', { name: 'globex-wh › db2 › u' })).toHaveCount(0);
	await expect(page).toHaveURL(/\/workbench$/);
});

test('at phone width the views rail sits above the dock, which keeps the full width', async ({
	page,
}) => {
	await page.setViewportSize({ width: 390, height: 844 });
	await answerReads(page);
	await page.goto('/workbench');
	await expect(page.getByRole('link', { name: shown(TABLES[0]) })).toBeVisible();
	const rail = await page.locator('aside').filter({ hasText: 'Views' }).boundingBox();
	const dock = await page.locator('.horizon-layout').first().boundingBox();
	if (!rail || !dock) throw new Error('the rail and the dock are both on the page');
	// The panels share the screen's width, not what a fixed-width rail leaves of it.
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
	// A slim inset, where the page keeps 20 px and a 56 px top.
	expect(heading.x - frame.x).toBeLessThanOrEqual(16);
	expect(heading.y - frame.y).toBeLessThanOrEqual(32);
	// The table's box fits the panel; a table wider than it scrolls inside that box.
	expect(card.x + card.width).toBeLessThanOrEqual(frame.x + frame.width + 1);
	// Its heading sits under the workbench's own h1.
	await expect(panel.getByRole('heading', { name: 'Tables', level: 2 })).toBeVisible();
});
