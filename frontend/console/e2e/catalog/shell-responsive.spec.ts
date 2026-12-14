import { test, expect, type Route, type Page } from '@playwright/test';
import { MOCK_CATALOG } from '../admin/ports';

// Responsive contract for the console's shell (#105, `#lib/shell`). It imports nothing page-specific
// and asserts nothing about a page's own content — every assertion is about chrome that every page
// inherits from `AppShell`:
//
//   1. the document never scrolls sideways (scrollWidth <= clientWidth) at any width, so a wide
//      table scrolls INSIDE its container and page content is never sliced off the viewport;
//   2. the account control never overlaps the breadcrumb — the top bar's one variable-width entry;
//   3. every page carries the same sidebar, whatever area it is in.
//
// Widths span the wide layout (1440, and 1024 = the collapse boundary itself), 900 and 600 (the widths
// a sideways-scrolling body was first screenshotted at), and 768 in between.

const json = (route: Route, body: unknown, status = 200) =>
	route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

// An estate admin: every sidebar row is a live link, the fullest rail the shell renders.
const ME_ADMIN = {
	sub: 'alice',
	name: 'Alice',
	email: 'alice@example.com',
	estate_admin: true,
	can_create_project: true,
	projects: [{ project: 'acme', role: 'admin' }],
};

// Deliberately long ids: a registry row wider than a 600px viewport is exactly what used to push
// the document sideways, so the overflow assertion has something real to contain.
const TABLES = [
	'acme-bronze$a-very-long-table-identifier-for-overflow-checking-at-every-width',
	'acme-silver$another-extremely-long-table-identifier-that-a-narrow-list-must-scroll',
	'acme-gold$catalog',
] as const;

/** The project's warehouses, each naming it: the project-scoped lists tell a row's project by them. */
const WAREHOUSES = ['acme-bronze', 'acme-silver', 'acme-gold'].map((id) => ({
	id,
	project: 'acme',
	bucket: id,
	root_uri: `s3://${id}`,
	status: 'active',
	created_at: '2026-07-01T00:00:00Z',
}));

/** A table as a list's table column names it: its own name, the namespace column beside it holding
 *  the path. */
const leaf = (id: string): string => id.slice(id.lastIndexOf('$') + 1);

const WIDTHS = [1440, 1024, 900, 768, 600];

/** The shell's collapse breakpoint (`SHELL_COLLAPSE_BREAKPOINT`) — BELOW it the sidebar is an
 *  off-canvas sheet; at or above it, a rail in the document. */
const COLLAPSE_AT = 1024;

test.beforeEach(async ({ page }) => {
	await page.route('**/api/catalog/**', (route) => {
		const path = new URL(route.request().url()).pathname.replace(/^.*\/api\/catalog/, '');
		if (path === '/management/v1/me') return json(route, ME_ADMIN);
		return route.fallback();
	});
	// Everything but `me` falls through to the mock catalog. This is the AUTH-OFF preview: no session,
	// so the bearer is "" — the one spec allowed to seed that shared bucket. The deliberately LONG table
	// ids are what stress the layout.
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, {
		data: {
			bearer: '',
			routes: {
				'GET /v1/table': { tables: TABLES },
				'GET /management/v1/warehouses': { warehouses: WAREHOUSES },
				// Each warehouse's own record: a table page the catalog does not describe links in its breadcrumb only
				// the ancestors it confirms (#901), and these are.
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

/** Land on a page route with the shell fully resolved: the identity has landed (so the account
 *  control is past its skeleton state) and, on the tables list, the rows have rendered. */
async function openShell(page: Page, path = '/projects/acme?tab=tables'): Promise<void> {
	await page.goto(path);
	await expect(page.getByRole('button', { name: 'Account' })).toBeVisible();
	if (path === '/projects/acme?tab=tables')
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

/** What a sidebar offers, in order: each row's name and, for a link, where it goes. The project's
 *  warehouse tree is left out: it opens to the page on screen, so it differs page by page by design. */
async function sidebarRows(page: Page): Promise<string[]> {
	const nav = page.getByRole('navigation', { name: 'Pages' });
	await expect(nav.getByRole('link', { name: 'Workbench', exact: true })).toBeVisible();
	return nav
		.locator(':is(a, [aria-disabled="true"]):not([data-testid="project-tree"] *)')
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
		'Access /projects/acme/access',
		'Activity /projects/acme/activity',
		'Users & roles /settings/access',
		'Events /admin/events',
		'Workbench /workbench',
	]) {
		expect(inProject).toContain(row);
	}
	for (const path of [
		'/projects/acme?tab=tables',
		'/projects/acme/access',
		`/projects/acme/tables/${encodeURIComponent(TABLES[2])}`,
	]) {
		await page.goto(path);
		await expect(page.getByRole('button', { name: 'Account' })).toBeVisible();
		expect(await sidebarRows(page), path).toEqual(inProject);
	}
	// Off any project the rail holds no project's rows.
	for (const path of ['/projects', '/admin/events', '/workbench']) {
		await page.goto(path);
		await expect(page.getByRole('button', { name: 'Account' })).toBeVisible();
		const rows = await sidebarRows(page);
		expect(rows, path).toEqual(inProject.filter((row) => !row.includes('/projects/acme')));
	}
	// One header row: the rail's toggle, the breadcrumb, the bell and the account menu, and no second
	// bar of page links.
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
	// The current page is the LAST crumb and is never the one that gets dropped (the label is the
	// table's own name, the last segment of its path, as written).
	const current = crumbs.locator('[data-slot="breadcrumb-page"]');
	await expect(current).toBeVisible();
	await expect(current).toHaveText(TABLES[0].split('$').at(-1) ?? '');
	// A middle segment is folded behind an ellipsis affordance rather than squeezing the trail…
	const ellipsis = crumbs.locator('[data-slot="breadcrumb-ellipsis"]');
	await expect(ellipsis).toBeVisible();
	// …and folding hides it from the ROW, not from the user: the skipped ancestor is still one click
	// away, so the trail stays navigable.
	await ellipsis.click();
	await expect(page.getByRole('menuitem', { name: 'acme-bronze' })).toHaveAttribute(
		'href',
		'/projects/acme/warehouses/acme-bronze',
	);
	await page.keyboard.press('Escape');
	// The breadcrumb bar itself never overflows its row.
	const fits = await crumbs.evaluate((el) => el.scrollWidth <= el.clientWidth + 1);
	expect(fits).toBe(true);
});

test('the breadcrumb is the path alone, and writes identifiers as they are', async ({ page }) => {
	await page.setViewportSize({ width: 1440, height: 900 });
	const trail = page.getByRole('navigation', { name: 'Breadcrumb' });
	// The crumbs are the list's items; a separator is drawn but is no item of the list.
	const crumbs = trail.getByRole('listitem');
	// innerText, not textContent: it is what the reader sees, CSS text-transform included, and an
	// identifier re-cased by a stylesheet misreports the data the page is about.
	const seen = { useInnerText: true } as const;

	// A catalog object's page: the trail starts at the project, then the object's path through its
	// warehouse (ADR 0236), each segment printed exactly as the catalog names it.
	await page.goto(`/projects/acme/tables/${encodeURIComponent(TABLES[2])}`);
	await expect(page.getByRole('button', { name: 'Account' })).toBeVisible();
	await expect(crumbs).toHaveText(['acme', ...TABLES[2].split('$')], seen);
	// Separators go between crumbs: the trail starts with a name, and n crumbs have n - 1 separators.
	const separators = trail.locator('li[aria-hidden="true"]');
	await expect(trail.locator('li').first()).not.toHaveAttribute('aria-hidden', 'true');
	await expect(separators).toHaveCount(TABLES[2].split('$').length);

	// Users & roles is of the Estate group, so its first crumb is the group's plain text, as the
	// sidebar groups it; `/settings` is no page of its own.
	await page.goto('/settings/access');
	await expect(page.getByRole('button', { name: 'Account' })).toBeVisible();
	await expect(crumbs).toHaveText(['Estate', 'Users & roles'], seen);
	await page.goto('/settings');
	await expect(page.getByRole('heading', { level: 1 })).toHaveText('Page not found');
	await page.goto('/projects');
	await expect(page.getByRole('button', { name: 'Account' })).toBeVisible();
	await expect(crumbs).toHaveText(['Projects'], seen);
});

test(`the sidebar is off-canvas below ${COLLAPSE_AT}px and on-canvas above it (#105)`, async ({
	page,
}) => {
	await page.setViewportSize({ width: 1440, height: 900 });
	await openShell(page);
	// Desktop: the app nav is laid out in the document.
	await expect(page.locator('[data-slot="sidebar"][data-state="expanded"]')).toBeVisible();

	await page.setViewportSize({ width: 600, height: 900 });
	// Mobile: no in-document sidebar at all — it becomes a sheet behind the trigger.
	await expect(page.locator('[data-slot="sidebar"][data-state]')).toHaveCount(0);
	await page.getByRole('button', { name: 'Toggle Sidebar' }).click();
	await expect(page.locator('[data-sidebar="sidebar"][data-mobile="true"]')).toBeVisible();
});

/** Open the phone-width sheet from its trigger with the keyboard, on the tables list. */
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
	// Each row is a tooltip trigger on the desktop rail; in the sheet none takes the key.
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
	// The card is bounded by the viewport…
	expect(measured.cardWidth).toBeLessThanOrEqual(600);
	expect(measured.cardRight).toBeLessThanOrEqual(600);
	// …the wide table scrolls inside it…
	expect(measured.scrolls).toBe(true);
	// …and the document is never pushed sideways instead.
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
			// The page's column is the h1's block: a capped column is narrower than the inset by far
			// more than its padding.
			const column = h1.closest('section, header')!.getBoundingClientRect().width;
			return { main, column };
		});
		expect(measured.column, path).toBeGreaterThanOrEqual(measured.main - 64);
	}
});
