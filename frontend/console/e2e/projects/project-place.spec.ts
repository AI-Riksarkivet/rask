import { expect, test, type Page } from '@playwright/test';
import { ME_ADMIN, ME_MEMBER, signIn, TOKEN } from '../session';
import { seed as seedFor } from '../mock-client';

// The console lives inside a project (ADR 0236): `/` opens the reader's project, the sidebar is the open
// project's (a switcher, its warehouses as a tree read one level per expand, its Access and Activity),
// a page of an object under the wrong project moves to the right one, and a box on the Overview finds
// the project's namespaces and tables by name from the listings already answered.

const WAREHOUSE = {
	id: 'acme-wh',
	project: 'acme',
	bucket: 'acme-bucket',
	root_uri: 's3://acme-bucket',
	status: 'active',
	created_at: '2026-07-01T00:00:00Z',
};

const PROJECT = {
	project: 'acme',
	warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
	admins: [],
};

let token: string;

const seed = (page: Page, routes: Record<string, unknown>): Promise<void> =>
	seedFor(page, token, routes);

test.beforeEach(async ({ context }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
});

test('`/` is Home: it opens no project by itself, and names each project the reader can reach', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': { ...ME_MEMBER, projects: [{ project: 'acme', role: 'member' }] },
		'GET /management/v1/projects': { projects: [] },
		'GET /management/v1/warehouses': { warehouses: [WAREHOUSE] },
		'GET /management/v1/projects/acme': PROJECT,
	});
	await page.goto('/');
	const projects = page.getByTestId('home-projects');
	await expect(projects.getByRole('link', { name: 'acme', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme',
	);
	await expect(page).toHaveURL(/\/$/);
	await projects.getByRole('link', { name: 'acme', exact: true }).click();
	await expect(page.getByRole('heading', { name: 'acme', level: 1 })).toBeVisible();
});

test('a reader with no project is told so and shown the principal key to hand an admin', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': { ...ME_MEMBER, projects: [] },
		'GET /management/v1/projects': { projects: [] },
		'GET /management/v1/warehouses': { warehouses: [] },
	});
	await page.goto('/');
	const card = page.getByTestId('no-project');
	await expect(card.getByRole('heading', { name: 'No project yet', level: 1 })).toBeVisible();
	await expect(card.getByText(ME_MEMBER.sub, { exact: true })).toBeVisible();
	await expect(card.getByRole('button', { name: /copy/i })).toBeVisible();
	// The Estate's rows are there for them too, disabled with the reason; the picker is the switcher's
	// "All projects", with no row of its own.
	const estate = page.getByRole('navigation', { name: 'Pages' });
	await expect(estate.getByText('Only estate admins can open this.').first()).toBeVisible();
	await expect(estate.getByRole('link', { name: 'Events' })).toHaveCount(0);
	await expect(estate.getByRole('link', { name: 'Projects' })).toHaveCount(0);
	await page.getByTestId('project-switcher').click();
	await expect(page.getByRole('menuitem', { name: 'All projects' })).toHaveAttribute(
		'href',
		'/projects',
	);
});

test('`/`, the picker and the switcher read one answer: a project reached by a grant is in all three', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': { ...ME_MEMBER, projects: [] },
		'GET /management/v1/projects': { projects: [] },
		'GET /management/v1/warehouses': {
			warehouses: [WAREHOUSE, { ...WAREHOUSE, id: 'beta-wh', project: 'beta' }],
		},
	});
	await page.goto('/');
	const home = page.getByTestId('home-projects');
	await expect(home.getByRole('link', { name: 'acme', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme',
	);
	await expect(home.getByRole('link', { name: 'beta', exact: true })).toHaveAttribute(
		'href',
		'/projects/beta',
	);
	await page.goto('/projects');
	const main = page.locator('#main-content');
	await expect(main.getByRole('link', { name: /acme/ })).toHaveAttribute('href', '/projects/acme');
	await expect(main.getByRole('link', { name: /beta/ })).toHaveAttribute('href', '/projects/beta');
	await page.getByTestId('project-switcher').click();
	await expect(page.getByRole('menuitem', { name: 'beta' })).toBeVisible();
});

test('a listing that fails is said, with a retry, and never read as no project', async ({
	page,
}) => {
	const down = { status: 503, body: { detail: 'catalog unavailable' } };
	await seed(page, {
		'GET /management/v1/me': { ...ME_MEMBER, projects: [] },
		'GET /management/v1/projects': down,
		'GET /management/v1/warehouses': down,
	});
	// The warehouses listing is held until the pending state has been seen.
	let release: () => void = () => {};
	const held = new Promise<void>((resolve) => (release = resolve));
	await page.route('**/api/catalog/management/v1/warehouses', async (route) => {
		await held;
		await route.continue();
	});
	await page.goto('/');
	await expect(page.getByTestId('landing-pending')).toBeVisible();
	release();
	const failed = page.getByTestId('landing-failed');
	await expect(failed).toContainText(
		'The projects listing did not answer: the catalog is unavailable (HTTP 503).',
	);
	await expect(failed).toContainText('The warehouses listing did not answer');
	await expect(failed.getByRole('button', { name: 'Retry' })).toBeVisible();
	await expect(page.getByText('No project yet')).toHaveCount(0);
	// The switcher says the same, and never that there is no project to reach.
	await page.getByTestId('project-switcher').click();
	await expect(page.getByTestId('switcher-failed').first()).toContainText('HTTP 503');
	await expect(page.getByText('No project you can reach')).toHaveCount(0);
});

test('provisioning a warehouse shows it in the sidebar’s tree and the Overview’s summary', async ({
	page,
}) => {
	const added = { ...WAREHOUSE, id: 'acme-new', bucket: 'acme-new' };
	await seed(page, {
		'GET /management/v1/me': { ...ME_ADMIN, projects: [{ project: 'acme', role: 'admin' }] },
		'GET /management/v1/projects/acme': PROJECT,
		'GET /management/v1/warehouses': { warehouses: [WAREHOUSE] },
		'POST /management/v1/warehouses': added,
	});
	// The catalog's world after the create, seeded while the create is in flight.
	await page.route('**/api/catalog/management/v1/warehouses', async (route) => {
		if (route.request().method() === 'POST') {
			await seed(page, {
				'GET /management/v1/projects/acme': {
					...PROJECT,
					warehouses: [
						...PROJECT.warehouses,
						{ id: 'acme-new', bucket: 'acme-new', status: 'active' },
					],
				},
				'GET /management/v1/warehouses': { warehouses: [WAREHOUSE, added] },
			});
		}
		await route.continue();
	});
	await page.goto('/projects/acme?tab=warehouses');
	const tree = page.getByTestId('project-tree');
	await expect(tree.getByRole('treeitem', { name: 'acme-wh', exact: true })).toBeVisible();
	await page.getByLabel('Warehouse id').fill('acme-new');
	await page.getByRole('button', { name: 'Provision' }).click();
	await expect(tree.getByRole('treeitem', { name: 'acme-new', exact: true })).toBeVisible();
	await page.getByRole('tab', { name: 'overview' }).click();
	await expect(
		page.locator('[data-slot="hierarchy-node"]', { hasText: 'acme-new' }),
	).toHaveAttribute('href', '/projects/acme/warehouses/acme-new');
});

test('the sidebar is the open project’s: its switcher, and its warehouses read one level per expand', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': { ...ME_ADMIN, projects: [{ project: 'acme', role: 'admin' }] },
		'GET /management/v1/projects': {
			projects: [
				{ project: 'acme', warehouses: [] },
				{ project: 'beta', warehouses: [] },
			],
		},
		'GET /management/v1/warehouses': { warehouses: [WAREHOUSE] },
		'GET /management/v1/projects/acme': PROJECT,
		'GET /v1/namespace/acme-wh/list': { namespaces: ['bronze'] },
		'GET /v1/namespace/acme-wh%24bronze/list': { namespaces: [] },
		'GET /v1/namespace/acme-wh%24bronze/table/list': { tables: ['orders'] },
	});
	const listed: string[] = [];
	page.on('request', (req) => {
		const path = new URL(req.url()).pathname;
		if (path.endsWith('/list')) listed.push(decodeURIComponent(path));
	});
	// The Access page, which reads nothing below the project itself (the Overview draws the hierarchy).
	await page.goto('/projects/acme/access');
	const switcher = page.getByTestId('project-switcher');
	await expect(switcher).toContainText('acme');

	const tree = page.getByTestId('project-tree');
	await expect(tree.getByRole('tree', { name: 'Warehouses of acme' })).toBeVisible();
	const warehouse = tree.getByRole('treeitem', { name: 'acme-wh', exact: true });
	await expect(warehouse).toBeVisible();
	// Every child of the sidebar's lists is a list item.
	await expect(page.locator('nav[aria-label=Pages] ul > div')).toHaveCount(0);
	await expect(warehouse).toHaveAttribute('href', '/projects/acme/warehouses/acme-wh');
	await expect(warehouse).toHaveAttribute('aria-expanded', 'false');
	// Nothing below a warehouse is read until it is opened, however long the page is left.
	await page.waitForLoadState('networkidle');
	expect(listed.filter((p) => p.includes('/v1/namespace/acme-wh'))).toEqual([]);
	// Opened from the keyboard, without leaving the page.
	await warehouse.press('ArrowRight');
	await expect(warehouse).toHaveAttribute('aria-expanded', 'true');
	const namespace = tree.getByRole('treeitem', { name: 'bronze', exact: true });
	await expect(namespace).toHaveAttribute('href', '/projects/acme/namespaces/acme-wh%24bronze');
	await expect(page).toHaveURL(/\/projects\/acme\/access$/);
	expect(listed.some((p) => p.endsWith('/v1/namespace/acme-wh/list'))).toBe(true);
	expect(listed.filter((p) => p.includes('acme-wh$bronze'))).toEqual([]);
	// Opened by its chevron, which follows no link either.
	await namespace.locator('[data-slot="file-tree-toggle"]').click();
	await expect(namespace).toHaveAttribute('aria-expanded', 'true');
	await expect(page).toHaveURL(/\/projects\/acme\/access$/);
	const orders = tree.getByRole('treeitem', { name: 'orders', exact: true });
	await expect(orders).toHaveAttribute('href', '/projects/acme/tables/acme-wh%24bronze%24orders');
	// A table is picked by going to its page, which is then the selected row.
	await orders.click();
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/acme-wh%24bronze%24orders$/);
	await expect(orders).toHaveAttribute('aria-current', 'page');

	// The switcher moves to another project by its URL alone.
	await switcher.click();
	await page.getByRole('menuitem', { name: 'beta' }).click();
	await expect(page).toHaveURL(/\/projects\/beta$/);
});

test('a tree level whose listing fails says so on its own line, and the rest of the tree still answers', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': { ...ME_ADMIN, projects: [{ project: 'acme', role: 'admin' }] },
		'GET /management/v1/projects/acme': PROJECT,
		'GET /v1/namespace/acme-wh/list': { namespaces: ['bronze', 'silver'] },
		'GET /v1/namespace/acme-wh%24bronze/list': { namespaces: [] },
		'GET /v1/namespace/acme-wh%24bronze/table/list': { status: 503, body: { detail: 'down' } },
		'GET /v1/namespace/acme-wh%24silver/list': { namespaces: [] },
		'GET /v1/namespace/acme-wh%24silver/table/list': { tables: ['orders'] },
	});
	await page.goto('/projects/acme/access');
	const tree = page.getByTestId('project-tree');
	const row = (name: string) => tree.getByRole('treeitem', { name, exact: true });
	await row('acme-wh').press('ArrowRight');
	await row('bronze').press('ArrowRight');
	const bronzeGroup = page.locator(`[id="${await row('bronze').getAttribute('aria-owns')}"]`);
	await expect(bronzeGroup).toContainText('Its tables could not be listed: HTTP 503.');
	await expect(row('bronze')).toHaveAttribute('aria-expanded', 'true');
	await row('silver').press('ArrowRight');
	await expect(row('orders')).toHaveAttribute(
		'href',
		'/projects/acme/tables/acme-wh%24silver%24orders',
	);
});

test('a page of an object under another project moves to the project that holds it', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': { ...ME_ADMIN, projects: [{ project: 'acme', role: 'admin' }] },
		'GET /management/v1/warehouses/acme-wh': WAREHOUSE,
		'GET /management/v1/projects/acme': PROJECT,
	});
	await page.goto('/projects/beta/namespaces/acme-wh%24bronze');
	await expect(page).toHaveURL(/\/projects\/acme\/namespaces\/acme-wh%24bronze$/);
});

test('a warehouse without a record the reader can read stays put, said as one they cannot see', async ({
	page,
}) => {
	// The registry lists it and the record answers 404 (it went between the two reads): it is not the
	// estate's own, which is the warehouse the root listing answers and the registry does not.
	await seed(page, {
		'GET /management/v1/me': { ...ME_MEMBER, projects: [{ project: 'acme', role: 'member' }] },
		'GET /management/v1/projects/acme': PROJECT,
		'GET /management/v1/warehouses': {
			warehouses: [WAREHOUSE, { ...WAREHOUSE, id: 'gone-wh' }],
		},
		'GET /management/v1/warehouses/gone-wh': { status: 404, body: { detail: 'not found' } },
		'GET /v1/namespace/%24/list': { namespaces: ['acme-wh', 'gone-wh'] },
	});
	await page.goto('/projects/acme/warehouses/gone-wh');
	await expect(page.getByTestId('warehouse-not-visible')).toContainText(
		'No warehouse gone-wh that you can see',
	);
	await expect(page).toHaveURL(/\/projects\/acme\/warehouses\/gone-wh$/);
});

test('a reader granted a table in the estate’s own warehouse opens its page there', async ({
	page,
}) => {
	// No estate admin: the catalog grants this reader the one table, and its page is theirs to open.
	const TABLE = 'lance_catalog%24ns%24t';
	await seed(page, {
		'GET /management/v1/me': { ...ME_MEMBER, projects: [] },
		'GET /management/v1/warehouses': { warehouses: [] },
		'GET /management/v1/warehouses/lance_catalog': { status: 404, body: { detail: 'not found' } },
		'GET /v1/namespace/%24/list': { namespaces: ['lance_catalog'] },
		[`POST /v1/table/${TABLE}/describe`]: {
			version: 1,
			location: 's3://lance-catalog/ns/t',
			schema: { fields: [{ name: 'id', type: 'int64', nullable: false }] },
			metadata: {},
		},
		[`POST /v1/table/${TABLE}/stats`]: { num_rows: 1, total_bytes: 64, num_indices: 0 },
	});
	await page.goto(`/estate/tables/${TABLE}`);
	await expect(page).toHaveURL(new RegExp(`/estate/tables/${TABLE}$`));
	await expect(page.getByRole('heading', { name: 'Stats' })).toBeVisible();
});

test('the Overview finds the project’s namespaces and tables by name', async ({ page }) => {
	await seed(page, {
		'GET /management/v1/me': { ...ME_ADMIN, projects: [{ project: 'acme', role: 'admin' }] },
		'GET /management/v1/projects/acme': PROJECT,
		'GET /v1/table': {
			tables: ['acme-wh$bronze$orders', 'acme-wh$bronze$users', 'other$x$orders'],
		},
		'GET /v1/namespace/acme-wh/list': { namespaces: ['bronze', 'gold'] },
	});
	await page.goto('/projects/acme');
	await page.getByRole('searchbox').fill('ORD');
	const results = page.getByTestId('project-search-results');
	await expect(results.getByRole('link', { name: 'acme-wh › bronze › orders' })).toHaveAttribute(
		'href',
		'/projects/acme/tables/acme-wh%24bronze%24orders',
	);
	// Only this project's: a table in another project's warehouse is not found here.
	await expect(results.getByRole('link')).toHaveCount(1);
	await page.getByRole('searchbox').fill('gol');
	await expect(results.getByRole('link', { name: 'acme-wh › gold' })).toHaveAttribute(
		'href',
		'/projects/acme/namespaces/acme-wh%24gold',
	);
});
