import { expect, test, type Page } from '@playwright/test';
import { ME_ADMIN, ME_MEMBER, signIn, TOKEN } from '../session';
import { seed as seedFor } from '../mock-client';
import { tableStats } from '../table-figures';
import { warehouse } from '../warehouse';

// Finding one's way in a project: Home, the project switcher, the tree of warehouses beside the page,
// and the move to the right address when an object is opened under another project.

const WAREHOUSE = warehouse('acme-wh', { bucket: 'acme-bucket' });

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

test('a reader with no project is told so, shown the principal key to hand an admin, and can check again', async ({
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
	const estate = page.getByRole('navigation', { name: 'Pages' });
	await expect(estate.getByText('Only estate admins can open this.').first()).toBeVisible();
	await expect(estate.getByRole('link', { name: 'Events' })).toHaveCount(0);
	await expect(estate.getByRole('link', { name: 'Projects' })).toHaveCount(0);
	await page.getByTestId('project-switcher').click();
	await expect(page.getByRole('menuitem', { name: 'All projects' })).toHaveAttribute(
		'href',
		'/projects',
	);
	await page.keyboard.press('Escape');

	const again = card.getByRole('button', { name: 'Check again' });
	await again.click();
	await expect(card).toContainText(/Asked again at \d{2}:\d{2}:\s+nothing new\./);
	await seed(page, {
		'GET /management/v1/me': { ...ME_MEMBER, projects: [{ project: 'acme', role: 'member' }] },
	});
	await again.click();
	await expect(
		page.getByTestId('home-projects').getByRole('link', { name: 'acme', exact: true }),
	).toBeVisible();
});

test('someone who only holds a grant in a project finds it, opens it, and is asked for nothing they may not read', async ({
	page,
}) => {
	// The catalog leaves out who the admins are.
	const seen = { ...PROJECT, admins: null };
	await seed(page, {
		'GET /management/v1/me': { ...ME_MEMBER, projects: [] },
		'GET /management/v1/projects': { projects: [seen] },
		'GET /management/v1/warehouses': { warehouses: [WAREHOUSE] },
		'GET /management/v1/projects/acme': seen,
		'POST /management/v1/access/my-permissions': {
			results: [{ kind: 'project', id: 'acme', permissions: { can_get_metadata: true } }],
		},
	});
	const asked: string[] = [];
	page.on('request', (req) => {
		const { pathname } = new URL(req.url());
		if (/\/projects\/acme\/(policies|labels|members|roles|access\/\w+)$/.test(pathname))
			asked.push(pathname);
	});
	await page.goto('/projects');
	await page.locator('#main-content').getByRole('link', { name: /acme/ }).click();
	await expect(page.getByTestId('project-switcher')).toContainText('acme');
	await expect(page.getByRole('main')).toContainText(
		'You are not a member, so you see only what you were given access to.',
	);
	await expect(page.getByTestId('project-maintenance-fact')).toHaveText(
		'Shown to the admins of this project',
	);
	await expect(page.getByTestId('project-labels-fact')).toHaveText(
		'Shown to the members of this project',
	);
	for (const [row, says] of [
		['Members', 'Who holds access on this project is for its security admins to see.'],
		['Roles', 'The roles of this project are for its members to see.'],
		['Access', 'You can see this project. Who can reach it is for'],
	] as const) {
		await page.getByRole('navigation', { name: 'Pages' }).getByRole('link', { name: row }).click();
		await expect(page.getByRole('main')).toContainText(says);
	}
	expect(asked).toEqual([]);
});

test('a listing of projects that fails is said, with a retry, and never read as no project', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': { ...ME_MEMBER, projects: [] },
		'GET /management/v1/projects': { status: 503, body: { detail: 'catalog unavailable' } },
	});
	// The listing is held back until the page has shown that it is loading.
	let release: () => void = () => {};
	const held = new Promise<void>((resolve) => (release = resolve));
	await page.route('**/api/catalog/management/v1/projects', async (route) => {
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
	await expect(failed.getByRole('button', { name: 'Try again' })).toBeVisible();
	await expect(page.getByText('No project yet')).toHaveCount(0);
	await page.getByTestId('project-switcher').click();
	await expect(page.getByTestId('switcher-failed')).toContainText('HTTP 503');
	await expect(page.getByText('No project you can reach')).toHaveCount(0);
});

test('a new warehouse stands in the tree beside the page and in the Overview’s summary', async ({
	page,
}) => {
	const added = { ...WAREHOUSE, id: 'acme-new', bucket: 'acme-new' };
	await seed(page, {
		'GET /management/v1/me': { ...ME_ADMIN, projects: [{ project: 'acme', role: 'admin' }] },
		'GET /management/v1/projects/acme': PROJECT,
		'GET /management/v1/warehouses': { warehouses: [WAREHOUSE] },
		'POST /management/v1/warehouses': added,
	});
	// Seeds what the catalog answers after the create, before the create itself is answered.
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
	await page.goto('/projects/acme/warehouses');
	const tree = page.getByRole('tree', { name: 'Warehouses of acme' });
	await expect(tree.getByRole('treeitem', { name: 'acme-wh', exact: true })).toBeVisible();
	await page.getByRole('button', { name: 'New warehouse' }).click();
	const dialog = page.getByRole('dialog', { name: 'New warehouse' });
	await dialog.getByLabel('Name', { exact: true }).fill('acme-new');
	await dialog.getByRole('button', { name: 'Create warehouse' }).click();
	await expect(tree.getByRole('treeitem', { name: 'acme-new', exact: true })).toBeVisible();
	const menu = page.getByRole('navigation', { name: 'Pages' });
	await menu.getByRole('link', { name: 'Overview', exact: true }).click();
	await expect(
		page.getByRole('main').getByRole('link', { name: '2 warehouses', exact: true }),
	).toBeVisible();
});

test('the tree stands beside the page, is read one level per expand, and moves no row of the menu', async ({
	page,
}) => {
	// Enough tables that the last one lies below the window.
	const tables = [...Array.from({ length: 60 }, (_, i) => `filler_${i}`), 'orders'];
	await seed(page, {
		'GET /management/v1/me': { ...ME_ADMIN, projects: [{ project: 'acme', role: 'admin' }] },
		'GET /management/v1/projects': {
			projects: [
				{ project: 'acme', warehouses: [], admins: [] },
				{ project: 'beta', warehouses: [], admins: [] },
			],
		},
		'GET /management/v1/warehouses': { warehouses: [WAREHOUSE] },
		// A lone warehouse would open by itself.
		'GET /management/v1/projects/acme': {
			...PROJECT,
			warehouses: [...PROJECT.warehouses, { id: 'cold-wh', bucket: 'cold', status: 'active' }],
		},
		'GET /management/v1/projects/beta': {
			project: 'beta',
			warehouses: [{ id: 'beta-wh', bucket: 'beta', status: 'active' }],
			admins: [],
		},
		'GET /v1/namespace/acme-wh/list': { namespaces: ['bronze'] },
		'GET /v1/namespace/acme-wh%24bronze/list': { namespaces: [] },
		'GET /v1/namespace/acme-wh%24bronze/table/list': { tables },
	});
	const listed: string[] = [];
	page.on('request', (req) => {
		const path = new URL(req.url()).pathname;
		if (path.endsWith('/list')) listed.push(decodeURIComponent(path));
	});
	const readsUnder = (warehouse: string) =>
		listed.filter((p) => p.includes(`/v1/namespace/${warehouse}`));
	await page.clock.install();
	// The list of warehouses reads no namespaces or tables itself, so every such read is the tree's.
	await page.goto('/projects/acme/warehouses');
	const switcher = page.getByTestId('project-switcher');
	await expect(switcher).toContainText('acme');
	const menu = page.getByRole('navigation', { name: 'Pages' });
	await expect(menu.getByRole('tree')).toHaveCount(0);
	const members = menu.getByRole('link', { name: 'Members', exact: true });
	const place = await members.boundingBox();

	const tree = page
		.getByRole('navigation', { name: 'Warehouses' })
		.getByRole('tree', { name: 'Warehouses of acme' });
	const warehouse = tree.getByRole('treeitem', { name: 'acme-wh', exact: true });
	await expect(warehouse).toHaveAttribute('href', '/projects/acme/warehouses/acme-wh');
	await expect(warehouse).toHaveAttribute('aria-expanded', 'false');
	// Nothing below a warehouse is read until it is opened.
	await page.waitForLoadState('networkidle');
	expect(readsUnder('acme-wh')).toEqual([]);
	await warehouse.press('ArrowRight');
	await expect(warehouse).toHaveAttribute('aria-expanded', 'true');
	const namespace = tree.getByRole('treeitem', { name: 'bronze', exact: true });
	await expect(namespace).toHaveAttribute('href', '/projects/acme/namespaces/acme-wh%24bronze');
	await expect(page).toHaveURL(/\/projects\/acme\/warehouses$/);
	expect(listed.some((p) => p.endsWith('/v1/namespace/acme-wh/list'))).toBe(true);
	expect(listed.filter((p) => p.includes('acme-wh$bronze'))).toEqual([]);
	// The arrow opens the row without following its link.
	await namespace.locator('[data-slot="file-tree-toggle"]').click();
	await expect(namespace).toHaveAttribute('aria-expanded', 'true');
	await expect(page).toHaveURL(/\/projects\/acme\/warehouses$/);
	const orders = tree.getByRole('treeitem', { name: 'orders', exact: true });
	await expect(orders).toHaveAttribute('href', '/projects/acme/tables/acme-wh%24bronze%24orders');
	expect(await members.boundingBox()).toEqual(place);
	// Opening one row reads no other row again, however long ago that one was read.
	const readSoFar = readsUnder('acme-wh');
	const cold = tree.getByRole('treeitem', { name: 'cold-wh', exact: true });
	await page.clock.fastForward('00:10');
	await cold.press('ArrowRight');
	await expect.poll(() => readsUnder('cold-wh')).toHaveLength(1);
	expect(readsUnder('acme-wh')).toEqual(readSoFar);
	await orders.click();
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/acme-wh%24bronze%24orders$/);
	await expect(orders).toHaveAttribute('aria-current', 'page');
	// A page opened by its address has its row in view, however far down it lies.
	await page.reload();
	await expect(orders).toBeInViewport();
	// A level that the reader closes stays closed on that page. Coming back to the page opens it again.
	await warehouse.press('ArrowLeft');
	await expect(warehouse).toHaveAttribute('aria-expanded', 'false');
	await members.click();
	await expect(page.getByRole('heading', { name: 'Members', level: 1 })).toBeVisible();
	await page.goBack();
	await expect(orders).toBeInViewport();

	// What the reader opened in one project is not read in another.
	await cold.press('ArrowRight');
	await expect.poll(() => readsUnder('cold-wh')).toHaveLength(2);
	const readInAcme = readsUnder('acme-wh');
	await switcher.click();
	await page.getByRole('menuitem', { name: 'beta' }).click();
	await expect(page).toHaveURL(/\/projects\/beta$/);
	await page.clock.fastForward('00:10');
	await menu.getByRole('link', { name: 'Warehouses', exact: true }).click();
	const other = page.getByRole('tree', { name: 'Warehouses of beta' });
	await expect(other.getByRole('treeitem', { name: 'beta-wh', exact: true })).toBeVisible();
	await page.waitForLoadState('networkidle');
	expect(readsUnder('acme-wh')).toEqual(readInAcme);
	expect(readsUnder('cold-wh')).toHaveLength(2);
});

test('a click counts while the page before it is still fading out', async ({ page }) => {
	await seed(page, {
		'GET /management/v1/me': { ...ME_ADMIN, projects: [{ project: 'acme', role: 'admin' }] },
		'GET /management/v1/projects/acme': PROJECT,
	});
	await page.goto('/projects/acme');
	const menu = page.getByRole('navigation', { name: 'Pages' });
	const roles = await menu.getByRole('link', { name: 'Roles', exact: true }).boundingBox();
	// Signing in ends in a page change of its own.
	await page.waitForFunction(() => !document.documentElement.matches(':active-view-transition'));
	await page.addStyleTag({
		content:
			'::view-transition-group(*), ::view-transition-old(*), ::view-transition-new(*) { animation-duration: 60s !important; }',
	});
	await menu.getByRole('link', { name: 'Members', exact: true }).click();
	await page.waitForFunction(() =>
		document
			.getAnimations()
			.some(({ effect }) =>
				(effect as KeyframeEffect).pseudoElement?.startsWith('::view-transition'),
			),
	);
	// A locator's own click would wait until the fade has ended.
	await page.mouse.click(roles!.x + roles!.width / 2, roles!.y + roles!.height / 2);
	await expect(page).toHaveURL(/\/projects\/acme\/roles$/);
});

test('the tree is resized and hidden without loading the page beside it again, and stays as it was left', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': { ...ME_ADMIN, projects: [{ project: 'acme', role: 'admin' }] },
		'GET /management/v1/warehouses': { warehouses: [WAREHOUSE] },
		'GET /management/v1/projects/acme': PROJECT,
	});
	await page.clock.install();
	await page.goto('/projects/acme/warehouses');
	const column = page.getByRole('navigation', { name: 'Warehouses' });
	const divider = page.getByRole('separator', { name: 'Width of warehouses' });
	const width = async () => Math.round((await column.boundingBox())?.width ?? 0);
	// A half-written form shows that the page is still the same one.
	const draft = page.getByPlaceholder('Search warehouses…');
	await draft.fill('half-written');
	await expect(page.getByTestId('list-count')).toHaveText('0 of 1 warehouse');

	const start = await width();
	const handle = await divider.boundingBox();
	const at = { x: handle!.width / 2, y: 200 };
	await divider.hover({ position: at });
	await page.mouse.down();
	await page.mouse.move(handle!.x + at.x + 100, handle!.y + at.y, { steps: 4 });
	await page.mouse.up();
	await expect.poll(width).toBe(start + 100);
	await divider.press('ArrowLeft');
	await expect.poll(width).toBe(start + 84);

	const toggle = column.getByRole('button', { name: 'Warehouses', exact: true });
	await toggle.press('Enter');
	await expect(page.getByRole('tree')).toHaveCount(0);
	await expect(toggle).toBeFocused();
	await expect(draft).toHaveValue('half-written');
	// Showing the tree reads the project again. When that read fails, the tree and the page keep what they hold.
	await seed(page, {
		'GET /management/v1/projects/acme': { status: 503, body: { detail: 'down' } },
	});
	await page.clock.fastForward('00:10');
	await toggle.press('Enter');
	await expect(page.getByTestId('out-of-date')).toBeVisible();
	await expect(page.getByRole('tree')).toBeVisible();
	await expect(draft).toHaveValue('half-written');
	await toggle.press('Enter');

	await page.reload();
	await expect(toggle).toHaveAttribute('aria-expanded', 'false');
	await toggle.press('Enter');
	const unread = column.getByTestId('read-failed');
	await expect(unread).toContainText(
		'The warehouses could not be read: the catalog is unavailable (HTTP 503).',
	);
	// The place asks again by itself.
	await seed(page, { 'GET /management/v1/projects/acme': PROJECT });
	await page.clock.fastForward('00:30');
	await expect(page.getByRole('tree')).toBeVisible();
	await expect.poll(width).toBe(start + 84);
	await divider.dblclick();
	await expect.poll(width).toBe(start);
	// A window too small for the width draws the column narrower, and forgets nothing.
	await divider.press('End');
	const widest = await width();
	await page.setViewportSize({ width: 1024, height: 720 });
	await expect.poll(width).toBeLessThan(widest);
	await divider.press('ArrowRight');
	await page.setViewportSize({ width: 1280, height: 720 });
	await expect.poll(width).toBe(widest);
});

test('Warehouses, Namespaces and Tables are pages of their own, each under its one name', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': { ...ME_ADMIN, projects: [{ project: 'acme', role: 'admin' }] },
		'GET /management/v1/warehouses': { warehouses: [WAREHOUSE] },
		'GET /management/v1/projects/acme': PROJECT,
	});
	await page.goto('/projects/acme');
	await expect(page.getByRole('heading', { name: 'acme', level: 1 })).toBeVisible();
	await expect(page.getByRole('tablist')).toHaveCount(0);
	const row = page
		.getByRole('navigation', { name: 'Pages' })
		.getByRole('link', { name: 'Warehouses', exact: true });
	await row.click();
	await page.getByRole('tab', { name: 'warehouses' }).focus();
	for (const name of ['Warehouses', 'Namespaces', 'Tables']) {
		await expect(page).toHaveURL(new RegExp(`/projects/acme/${name.toLowerCase()}$`));
		await expect(page).toHaveTitle(`${name} · acme · rask`);
		await expect(page.getByRole('heading', { level: 1 })).toHaveText(name);
		await expect(page.locator('[data-slot="breadcrumb-page"]')).toHaveText(name);
		await expect(row).toHaveAttribute('data-active', 'true');
		// The strip keeps the keyboard while the page under it changes.
		await expect(page.getByRole('tab', { name: name.toLowerCase() })).toBeFocused();
		await page.keyboard.press('ArrowRight');
	}
});

test('a tree level whose listing fails says so on its own line with a way to try again, and the rest of the tree still answers', async ({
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
	await page.goto('/projects/acme/warehouses');
	const tree = page.getByRole('tree', { name: 'Warehouses of acme' });
	const row = (name: string) => tree.getByRole('treeitem', { name, exact: true });
	// The project's one warehouse is open from the start.
	await row('bronze').press('ArrowRight');
	const bronzeGroup = page.locator(`[id="${await row('bronze').getAttribute('aria-owns')}"]`);
	await expect(bronzeGroup).toContainText(
		'Its tables could not be listed: the catalog is unavailable (HTTP 503).',
	);
	await expect(row('bronze')).toHaveAttribute('aria-expanded', 'true');
	await row('silver').press('ArrowRight');
	await expect(row('orders')).toHaveAttribute(
		'href',
		'/projects/acme/tables/acme-wh%24silver%24orders',
	);
	await seed(page, {
		'GET /v1/namespace/acme-wh%24bronze/table/list': { tables: ['events'] },
	});
	await row('Not listed. Try again').click();
	await expect(row('events')).toBeVisible();
	await expect(row('Not listed. Try again')).toHaveCount(0);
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
	// The warehouse was deleted between the two reads. The estate's own warehouse also has no record, but the list of
	// warehouses does not name that one.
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

test('the estate’s own warehouse has no row while nothing lies in it, and its page says what it is', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': ME_ADMIN,
		'GET /management/v1/warehouses': { warehouses: [WAREHOUSE] },
		'GET /management/v1/warehouses/lance_catalog': { status: 404, body: { detail: 'not found' } },
		'GET /v1/namespace/%24/list': { namespaces: ['acme-wh', 'lance_catalog'] },
		'GET /v1/namespace/lance_catalog/list': { namespaces: [] },
	});
	// The page says so once both lists that the row is made of are read.
	await page.goto('/estate/warehouses/lance_catalog');
	await expect(page.getByTestId('estate-warehouse')).toContainText('It belongs to no project');
	const pages = page.getByRole('navigation', { name: 'Pages' });
	await expect(pages.getByRole('link', { name: 'Users & roles' })).toBeVisible();
	await expect(pages.getByRole('link', { name: 'lance_catalog' })).toHaveCount(0);
});

test('a reader granted a table in the estate’s own warehouse opens its page there', async ({
	page,
}) => {
	// The reader is no estate admin and has a grant on this table alone.
	const TABLE = 'lance_catalog%24ns%24t';
	await seed(page, {
		'GET /management/v1/me': { ...ME_MEMBER, projects: [] },
		'GET /management/v1/warehouses': { warehouses: [] },
		'GET /management/v1/warehouses/lance_catalog': { status: 404, body: { detail: 'not found' } },
		'GET /v1/namespace/%24/list': { namespaces: ['lance_catalog'] },
		'GET /v1/namespace/lance_catalog/list': { namespaces: ['ns'] },
		'GET /v1/namespace/lance_catalog%24ns/list': { namespaces: [] },
		'GET /v1/namespace/lance_catalog%24ns/table/list': { tables: ['t'] },
		[`POST /v1/table/${TABLE}/describe`]: {
			version: 1,
			location: 's3://lance-catalog/ns/t',
			schema: { fields: [{ name: 'id', type: { type: 'int64' }, nullable: false }] },
			metadata: {},
		},
		[`POST /v1/table/${TABLE}/stats`]: tableStats(1),
	});
	await page.goto(`/estate/tables/${TABLE}`);
	await expect(page).toHaveURL(new RegExp(`/estate/tables/${TABLE}$`));
	await expect(page.getByRole('heading', { name: 'Stats' })).toBeVisible();
	const tree = page.getByRole('tree', { name: 'Warehouses of the estate' });
	await expect(tree.getByRole('treeitem', { name: 't', exact: true })).toHaveAttribute(
		'aria-current',
		'page',
	);
});
