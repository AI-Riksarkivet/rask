import { test, expect, type Route, type Page } from '@playwright/test';
import { MOCK_CATALOG } from '../admin/ports';

// The parts that `AppShell` gives every page, at several window widths: the page never scrolls sideways, the account
// button never covers the breadcrumb, and every page has the same sidebar.

const json = (route: Route, body: unknown, status = 200) =>
	route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

// For an estate admin every row of the sidebar is a link.
const ME_ADMIN = {
	sub: 'alice',
	name: 'Alice',
	email: 'alice@example.com',
	estate_admin: true,
	can_create_project: true,
	projects: [{ project: 'acme', role: 'admin' }],
};

// Long ids, so that a table row is wider than the narrowest window.
const TABLES = [
	'acme-bronze$a-very-long-table-identifier-for-overflow-checking-at-every-width',
	'acme-silver$another-extremely-long-table-identifier-that-a-narrow-list-must-scroll',
	'acme-gold$catalog',
] as const;

/** The lists find a table's project through its warehouse's record. */
const WAREHOUSES = ['acme-bronze', 'acme-silver', 'acme-gold'].map((id) => ({
	id,
	project: 'acme',
	bucket: id,
	root_uri: `s3://${id}`,
	status: 'active',
	created_at: '2026-07-01T00:00:00Z',
}));

/** The table's own name, as a list shows it. */
const leaf = (id: string): string => id.slice(id.lastIndexOf('$') + 1);

const WIDTHS = [1440, 1024, 900, 768, 600];

/** The design system's `SHELL_COLLAPSE_BREAKPOINT`, in pixels. In a narrower window the sidebar is a sheet. */
const COLLAPSE_AT = 1024;

test.beforeEach(async ({ page }) => {
	await page.route('**/api/catalog/**', (route) => {
		const path = new URL(route.request().url()).pathname.replace(/^.*\/api\/catalog/, '');
		if (path === '/management/v1/me') return json(route, ME_ADMIN);
		return route.fallback();
	});
	// Sign-in is off here, so the bearer is empty and all such tests share its state in the mock. No other test file may set
	// answers for it.
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, {
		data: {
			bearer: '',
			routes: {
				'GET /management/v1/tables': { tables: TABLES },
				'GET /management/v1/warehouses': { warehouses: WAREHOUSES },
				// The breadcrumb links only to warehouses that it can read.
				...Object.fromEntries(WAREHOUSES.map((w) => [`GET /management/v1/warehouses/${w.id}`, w])),
				'GET /management/v1/projects/acme': {
					project: 'acme',
					warehouses: WAREHOUSES.map(({ id, bucket, status }) => ({ id, bucket, status })),
					admins: [],
				},
			},
		},
	});
});

/** Opens a page and waits for the account button and, on the tables list, for the rows. */
async function openShell(page: Page, path = '/projects/acme/tables'): Promise<void> {
	await page.goto(path);
	await expect(page.getByRole('button', { name: 'Account' })).toBeVisible();
	if (path === '/projects/acme/tables')
		await expect(page.getByRole('link', { name: leaf(TABLES[2]), exact: true })).toBeVisible();
}

for (const width of WIDTHS) {
	test(`document never scrolls sideways at ${width}px (#105)`, async ({ page }) => {
		await page.setViewportSize({ width, height: 900 });
		await openShell(page);
		const doc = await page.evaluate(() => ({
			scrollWidth: document.documentElement.scrollWidth,
			clientWidth: document.documentElement.clientWidth,
			bodyScrollWidth: document.body.scrollWidth,
		}));
		expect(doc.scrollWidth).toBeLessThanOrEqual(doc.clientWidth);
		expect(doc.bodyScrollWidth).toBeLessThanOrEqual(doc.clientWidth);
	});

	test(`the account control never overlaps the breadcrumb at ${width}px (#105)`, async ({
		page,
	}) => {
		await page.setViewportSize({ width, height: 900 });
		await openShell(page, `/projects/acme/tables/${encodeURIComponent(TABLES[0])}`);
		const account = await page.getByRole('button', { name: 'Account' }).boundingBox();
		const crumbs = await page.getByRole('navigation', { name: 'Breadcrumb' }).boundingBox();
		expect(account).not.toBeNull();
		expect(crumbs).not.toBeNull();
		expect(
			crumbs!.x + crumbs!.width,
			'the breadcrumb runs under the account control',
		).toBeLessThanOrEqual(account!.x);
		expect(
			account!.x + account!.width,
			'the account control runs off the viewport',
		).toBeLessThanOrEqual(width);
	});
}

/** The sidebar's rows with their links. */
async function sidebarRows(page: Page): Promise<string[]> {
	const nav = page.getByRole('navigation', { name: 'Pages' });
	await expect(nav.getByRole('link', { name: 'Workbench', exact: true })).toBeVisible();
	return nav
		.locator(':is(a, [aria-disabled="true"])')
		.evaluateAll((els) =>
			els.map((el) => `${el.textContent?.trim() ?? ''} ${el.getAttribute('href') ?? '(disabled)'}`),
		);
}

test('every page of a project carries the same sidebar, and a page outside one the estate’s', async ({
	page,
}) => {
	await page.setViewportSize({ width: 1440, height: 900 });
	await openShell(page, '/projects/acme');
	const inProject = await sidebarRows(page);
	for (const row of [
		'Overview /projects/acme',
		'Warehouses /projects/acme/warehouses',
		'Access /projects/acme/access',
		'Activity /projects/acme/activity',
		'Users & roles /settings/access',
		'Events /admin/events',
		'Workbench /workbench',
	]) {
		expect(inProject).toContain(row);
	}
	for (const path of [
		'/projects/acme/tables',
		'/projects/acme/access',
		`/projects/acme/tables/${encodeURIComponent(TABLES[2])}`,
	]) {
		await page.goto(path);
		await expect(page.getByRole('button', { name: 'Account' })).toBeVisible();
		expect(await sidebarRows(page), path).toEqual(inProject);
	}
	// These pages are in no project.
	for (const path of ['/projects', '/admin/events', '/workbench']) {
		await page.goto(path);
		await expect(page.getByRole('button', { name: 'Account' })).toBeVisible();
		const rows = await sidebarRows(page);
		expect(rows, path).toEqual(inProject.filter((row) => !row.includes('/projects/acme')));
	}
	const header = page.locator('header');
	await expect(header.getByRole('navigation')).toHaveCount(1);
	await expect(header.getByRole('navigation', { name: 'Breadcrumb' })).toBeVisible();
});

test('the breadcrumb truncates MIDDLE segments and always shows the current page (#105)', async ({
	page,
}) => {
	await page.setViewportSize({ width: 600, height: 900 });
	await page.goto(`/projects/acme/tables/${encodeURIComponent(TABLES[0])}`);
	const crumbs = page.getByRole('navigation', { name: 'Breadcrumb' });
	// The last part is the current page and always stays visible.
	const current = crumbs.locator('[data-slot="breadcrumb-page"]');
	await expect(current).toBeVisible();
	await expect(current).toHaveText(TABLES[0].split('$').at(-1) ?? '');
	// The menu behind the ellipsis holds the parts in between.
	const ellipsis = crumbs.locator('[data-slot="breadcrumb-ellipsis"]');
	await expect(ellipsis).toBeVisible();
	await ellipsis.click();
	await expect(page.getByRole('menuitem', { name: 'acme-bronze' })).toHaveAttribute(
		'href',
		'/projects/acme/warehouses/acme-bronze',
	);
	await page.keyboard.press('Escape');
	const fits = await crumbs.evaluate((el) => el.scrollWidth <= el.clientWidth + 1);
	expect(fits).toBe(true);
});

test('the breadcrumb is the path alone, and writes identifiers as they are', async ({ page }) => {
	await page.setViewportSize({ width: 1440, height: 900 });
	const trail = page.getByRole('navigation', { name: 'Breadcrumb' });
	const crumbs = trail.getByRole('listitem');
	// The inner text includes what a stylesheet does to the case of a name.
	const seen = { useInnerText: true } as const;

	await page.goto(`/projects/acme/tables/${encodeURIComponent(TABLES[2])}`);
	await expect(page.getByRole('button', { name: 'Account' })).toBeVisible();
	await expect(crumbs).toHaveText(['acme', ...TABLES[2].split('$')], seen);
	const separators = trail.locator('li[aria-hidden="true"]');
	await expect(trail.locator('li').first()).not.toHaveAttribute('aria-hidden', 'true');
	await expect(separators).toHaveCount(TABLES[2].split('$').length);

	// `/settings` is no page, so the first part is the name of the sidebar's group, as text.
	await page.goto('/settings/access');
	await expect(page.getByRole('button', { name: 'Account' })).toBeVisible();
	await expect(crumbs).toHaveText(['Estate', 'Users & roles'], seen);
	await page.goto('/settings');
	await expect(page.getByRole('heading', { level: 1 })).toHaveText('Page not found');
	await page.goto('/projects');
	await expect(page.getByRole('button', { name: 'Account' })).toBeVisible();
	await expect(crumbs).toHaveText(['Projects'], seen);
});

test(`the menu stands in full at 1440px, as icons beside the tree below that, and below ${COLLAPSE_AT}px as a sheet that holds the tree`, async ({
	page,
}) => {
	const menu = page.locator('[data-slot="sidebar"][data-state]');
	const tree = page.getByRole('tree', { name: 'Warehouses of acme' });
	await page.setViewportSize({ width: 1440, height: 900 });
	await openShell(page);
	await expect(menu).toHaveAttribute('data-state', 'expanded');
	await expect(tree).toBeVisible();

	await page.setViewportSize({ width: 1280, height: 900 });
	await expect(menu).toHaveAttribute('data-state', 'collapsed');
	// With the tree hidden there is room for the menu again.
	const column = page
		.getByRole('navigation', { name: 'Warehouses' })
		.getByRole('button', { name: 'Warehouses', exact: true });
	await column.click();
	await expect(menu).toHaveAttribute('data-state', 'expanded');
	await column.click();
	await expect(menu).toHaveAttribute('data-state', 'collapsed');
	// What the reader chooses wins over the width.
	const toggle = page.locator('header').getByRole('button', { name: 'Toggle Sidebar' });
	await toggle.click();
	await expect(menu).toHaveAttribute('data-state', 'expanded');
	await expect(tree).toBeVisible();

	await page.setViewportSize({ width: 600, height: 900 });
	await expect(menu).toHaveCount(0);
	await expect(tree).toHaveCount(0);
	await toggle.click();
	const sheet = page.locator('[data-sidebar="sidebar"][data-mobile="true"]');
	await expect(sheet.getByRole('link', { name: 'Warehouses', exact: true })).toBeVisible();
	await expect(sheet.getByRole('tree', { name: 'Warehouses of acme' })).toBeVisible();

	// The row of the current page is in view when the sheet opens, and again when the tree is folded and unfolded.
	await page.route('**/v1/namespace/acme-bronze/list*', (route) =>
		json(route, { namespaces: Array.from({ length: 60 }, (_, i) => `ns_${i}`) }),
	);
	await page.goto(`/projects/acme/namespaces/${encodeURIComponent('acme-bronze$ns_59')}`);
	await toggle.click();
	const current = sheet.getByRole('treeitem', { name: 'ns_59', exact: true });
	await expect(current).toBeInViewport();
	const fold = sheet.getByRole('button', { name: 'Warehouses', exact: true });
	await fold.press('Enter');
	await expect(current).toHaveCount(0);
	await fold.press('Enter');
	await expect(current).toBeInViewport();
});

/** Opens the sidebar's sheet at phone width, with the keyboard. */
async function openSheet(page: Page) {
	await page.setViewportSize({ width: 390, height: 844 });
	await openShell(page);
	const toggle = page.getByRole('button', { name: 'Toggle Sidebar' });
	await toggle.focus();
	await page.keyboard.press('Enter');
	const sheet = page.locator('[data-sidebar="sidebar"][data-mobile="true"]');
	await expect(sheet).toBeVisible();
	return sheet;
}

test('at phone width Escape on one of the sheet’s rows closes it', async ({ page }) => {
	// A row with a tooltip would take the Escape key, so the sheet's rows must have none.
	const sheet = await openSheet(page);
	await sheet.getByRole('link', { name: 'Access' }).focus();
	await page.keyboard.press('Escape');
	await expect(sheet).toHaveCount(0);
});

test('at phone width the sheet has a close button that closes it', async ({ page }) => {
	const sheet = await openSheet(page);
	const close = sheet.getByRole('button', { name: 'Close' });
	await expect(close).toBeVisible();
	await close.click();
	await expect(sheet).toHaveCount(0);
});

test('at phone width picking a page in the sheet goes there and closes it', async ({ page }) => {
	const sheet = await openSheet(page);
	await sheet.getByRole('link', { name: 'Activity' }).click();
	await expect(page).toHaveURL(/\/projects\/acme\/activity$/);
	await expect(sheet).toHaveCount(0);
});

test('a closed group that holds the current page marks its heading', async ({ page }) => {
	await page.setViewportSize({ width: 1440, height: 900 });
	await openShell(page);
	await page.goto('/admin/events');
	const nav = page.getByRole('navigation', { name: 'Pages' });
	const estate = nav.getByRole('button', { name: /^Estate/ });
	await estate.click();
	await expect(nav.getByRole('link', { name: 'Events', exact: true })).toHaveCount(0);
	await expect(estate).toHaveAttribute('data-active', 'true');
	await expect(estate).toHaveAccessibleName(/holds the current page/);
});

test('a table wider than the viewport scrolls INSIDE its card (#105)', async ({ page }) => {
	await page.setViewportSize({ width: 600, height: 900 });
	await openShell(page);
	const card = page.locator('[data-slot="data-table-card"]');
	await expect(card).toBeVisible();
	const measured = await card.evaluate((el) => {
		const scroller = el.querySelector('[data-slot="table-container"]')!;
		return {
			cardWidth: el.getBoundingClientRect().width,
			cardRight: el.getBoundingClientRect().right,
			scrolls: scroller.scrollWidth > scroller.clientWidth,
		};
	});
	// The table scrolls inside its card.
	expect(measured.cardWidth).toBeLessThanOrEqual(600);
	expect(measured.cardRight).toBeLessThanOrEqual(600);
	expect(measured.scrolls).toBe(true);
	const doc = await page.evaluate(() => document.documentElement.scrollWidth);
	expect(doc).toBeLessThanOrEqual(600);
});

test('at 1440 px a page uses the width the shell gives it (#901)', async ({ page }) => {
	await page.setViewportSize({ width: 1440, height: 900 });
	for (const path of ['/projects', '/admin/events', '/projects/acme/activity']) {
		await openShell(page, path);
		const heading = page.getByRole('heading', { level: 1 });
		await expect(heading, path).toBeVisible();
		const measured = await heading.evaluate((h1) => {
			const main = h1.closest('main')!.getBoundingClientRect().width;
			// A page with a maximum width is narrower than `main` by far more than its padding.
			const column = h1.closest('section, header')!.getBoundingClientRect().width;
			return { main, column };
		});
		expect(measured.column, path).toBeGreaterThanOrEqual(measured.main - 64);
	}
});
