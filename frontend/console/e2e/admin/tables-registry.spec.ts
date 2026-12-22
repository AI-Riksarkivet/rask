import { expect, test, type Page } from '@playwright/test';
import { contrastRatios } from '../contrast';
import { tableFromIPC, Type } from 'apache-arrow';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { cellUnder } from '../table-cell';
import { tableStats } from '../table-stats';

// A project's Tables tab: the list with its labels, filters, sizes and sorting, and the form that declares a table or
// creates it with rows.

type Body = Record<string, unknown>;

let token: string;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

const calls = async (page: Page): Promise<Body[]> => {
	const res = await page.request.get(`${MOCK_CATALOG}/__mock/calls`, {
		headers: { authorization: `Bearer ${token}` },
	});
	return ((await res.json()) as { calls: Body[] }).calls;
};

const callTo = async (page: Page, path: string): Promise<Body | undefined> =>
	(await calls(page)).find((c) => c.path === path);

const seedLabelled = async (
	page: Page,
	objects: { id: string; labels: Record<string, string | null> }[],
): Promise<void> => {
	await seed(page, {
		'GET /management/v1/projects': {
			projects: [
				{
					project: 'acme',
					warehouses: [{ id: 'acme', bucket: 'acme', status: 'active' }],
					admins: [],
				},
			],
		},
		'GET /management/v1/warehouses': {
			warehouses: [
				{
					id: 'acme',
					project: 'acme',
					bucket: 'acme',
					root_uri: 's3://acme',
					status: 'active',
					created_at: '2026-07-01T00:00:00Z',
				},
			],
		},
	});
	await page.request.post(`${MOCK_CATALOG}/__mock/labels`, {
		data: {
			bearer: token,
			definitions: [
				{ project: 'acme', name: 'pii', scope: ['table'], kind: 'marker' },
				{ project: 'acme', name: 'owner', scope: ['table'], kind: 'free_text' },
			],
			objects: objects.map((o) => ({ kind: 'table', project: 'acme', ...o })),
		},
	});
};

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await seed(page, { 'GET /management/v1/tables': { tables: ['db1$existing'] } });
});

test('a person declares a table, and the list shows it', async ({ page }) => {
	await page.goto('/projects/acme?tab=tables');
	await expect(page.getByRole('link', { name: 'existing', exact: true })).toBeVisible();
	// Set before the click, because the page reads the list again as part of the write.
	await seed(page, {
		'GET /management/v1/tables': { tables: ['db1$existing', 'db1$fresh'] },
		'POST /v1/table/db1%24fresh/declare': { location: 's3://lance-catalog/db1$fresh' },
	});
	await page.getByRole('button', { name: 'Declare table' }).click();
	await page.getByLabel('Namespace').fill('db1');
	await page.getByLabel('Table name').fill('fresh');
	// The location stays empty, so that the catalog chooses it: the body must leave it out and not send an empty string.
	await page.getByRole('button', { name: 'Declare', exact: true }).click();
	await expect
		.poll(() => callTo(page, '/v1/table/db1%24fresh/declare'))
		.toEqual({ method: 'POST', path: '/v1/table/db1%24fresh/declare', body: {} });
	const declared = page.getByRole('status').filter({ hasText: 'declared db1$fresh' });
	await expect(declared).toContainText('declared db1$fresh @ s3://lance-catalog/db1$fresh');
	// A declared table has a name and no data yet.
	await expect(declared).toContainText('no data yet');
	await expect(declared).toContainText('appending rows to it is refused');
	await expect(page.getByRole('link', { name: 'fresh', exact: true })).toBeVisible();
});

test('a person declares a table at a location of their choice', async ({ page }) => {
	await page.goto('/projects/acme?tab=tables');
	// A click before Svelte has attached the listeners does nothing, so wait for a row first.
	await expect(page.getByRole('link', { name: 'existing', exact: true })).toBeVisible();
	await seed(page, { 'POST /v1/table/db1%24pinned/declare': { location: 's3://elsewhere' } });
	await page.getByRole('button', { name: 'Declare table' }).click();
	await page.getByLabel('Namespace').fill('db1');
	await page.getByLabel('Table name').fill('pinned');
	await page.getByLabel('Location').fill('s3://elsewhere/db1$pinned');
	await page.getByRole('button', { name: 'Declare', exact: true }).click();
	await expect
		.poll(() => callTo(page, '/v1/table/db1%24pinned/declare'))
		.toEqual({
			method: 'POST',
			path: '/v1/table/db1%24pinned/declare',
			body: { location: 's3://elsewhere/db1$pinned' },
		});
});

test('a person who may not declare a table is told so, and the list stays as it was', async ({
	page,
}) => {
	// The catalog asks `can_create_table` on the namespace.
	await seed(page, {
		'POST /v1/table/db1%24fresh/declare': { status: 403, body: { detail: 'forbidden' } },
	});
	await page.goto('/projects/acme?tab=tables');
	await expect(page.getByRole('link', { name: 'existing', exact: true })).toBeVisible();
	await page.getByRole('button', { name: 'Declare table' }).click();
	await page.getByLabel('Namespace').fill('db1');
	await page.getByLabel('Table name').fill('fresh');
	await page.getByRole('button', { name: 'Declare', exact: true }).click();
	await expect(page.getByRole('dialog').getByRole('alert')).toContainText(
		'Denied: declaring in db1 needs create access (can_create_table).',
	);
	await expect(page.getByRole('link', { name: 'fresh', exact: true })).toHaveCount(0);
});

// The catalog answers 404 to an insert into a table that is only declared, so the first rows go through its create
// endpoint.

test('a person creates a table with its first rows', async ({ page }) => {
	await page.goto('/projects/acme?tab=tables');
	await expect(page.getByRole('link', { name: 'existing', exact: true })).toBeVisible();
	await seed(page, {
		'GET /management/v1/tables': { tables: ['db1$existing', 'db1$fresh'] },
		'POST /v1/table/db1%24fresh/create': { version: 1 },
	});
	await page.getByRole('button', { name: 'Declare table' }).click();
	await page.getByLabel('Namespace').fill('db1');
	await page.getByLabel('Table name').fill('fresh');
	await page.getByLabel('Initial rows').fill('[{ "id": 1, "name": "a" }]');
	const sent = page.waitForRequest((req) => req.url().endsWith('/v1/table/db1%24fresh/create'));
	await page.getByRole('button', { name: 'Create with rows', exact: true }).click();
	// The table takes its schema from the rows, so a whole number must become an integer column.
	const bytes = (await sent).postDataBuffer();
	if (bytes === null) throw new Error('the create carried no body');
	const id = tableFromIPC(bytes).schema.fields.find((f) => f.name === 'id');
	expect(id?.typeId).toBe(Type.Int);
	expect(String(id?.type)).toBe('Int64');

	// The rows are sent as Arrow IPC. The mock records `null` for a body that is not JSON.
	await expect
		.poll(() => callTo(page, '/v1/table/db1%24fresh/create'))
		.toEqual({ method: 'POST', path: '/v1/table/db1%24fresh/create', body: null });
	await expect(await callTo(page, '/v1/table/db1%24fresh/declare')).toBeUndefined();
	await expect(page.getByRole('status').filter({ hasText: 'Created db1$fresh' })).toContainText(
		'Created db1$fresh with 1 row.',
	);
	// This write is no `command`, so the component itself must read the list again.
	await expect(page.getByRole('link', { name: 'fresh', exact: true })).toBeVisible();
});

test('a namespace named like a route group links to its own page, not the list', async ({
	page,
}) => {
	// `(staging)` is a valid name in the catalog, but SvelteKit's `resolve()` drops a path segment in parentheses.
	await seed(page, { 'GET /management/v1/tables': { tables: ['(staging)$pages'] } });
	await page.goto('/projects/acme?tab=tables');
	await expect(page.getByRole('link', { name: 'pages', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme/tables/(staging)%24pages',
	);
	await expect(
		page.locator('#main-content').getByRole('link', { name: '(staging)', exact: true }),
	).toHaveAttribute('href', '/projects/acme/namespaces/(staging)');
});

test('label chips, muted text and primary fills clear WCAG AA contrast in light and dark', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/tables': { tables: ['acme$raw$a', 'acme$raw$b', 'acme$curated$c'] },
	});
	await seedLabelled(page, [
		{ id: 'acme$raw$a', labels: { pii: null } },
		{ id: 'acme$curated$c', labels: { owner: 'data-eng' } },
	]);
	await page.goto('/projects/acme?tab=tables');
	await expect(page.getByText('owner=data-eng')).toBeVisible();
	// Otherwise a colour could be read in the middle of its transition.
	await page.addStyleTag({ content: '* { transition: none !important; }' });
	// A sample of the primary colour, as a button has it.
	await page.evaluate(() => {
		const probe = document.createElement('span');
		probe.className = 'bg-primary text-primary-foreground';
		probe.dataset['probe'] = 'primary';
		probe.textContent = 'primary';
		document.body.append(probe);
	});

	const ratios = (selector: string) => contrastRatios(page, selector);

	for (const dark of [false, true]) {
		await page.evaluate((on) => document.documentElement.classList.toggle('dark', on), dark);
		const chips = await ratios('[data-slot="label-chips"] [data-slot="badge"]');
		expect(chips.map((c) => c.text).sort()).toEqual(['owner=data-eng', 'pii']);
		for (const chip of chips)
			expect(chip.ratio, `${chip.text} chip, dark=${dark}`).toBeGreaterThanOrEqual(4.5);
		for (const head of await ratios('th'))
			expect(head.ratio, `header ${head.text}, dark=${dark}`).toBeGreaterThanOrEqual(4.5);
		const fills = await ratios('[data-probe="primary"], [data-slot="avatar-fallback"]');
		expect(fills.map((f) => f.text)).toContain('primary');
		for (const fill of fills)
			expect(fill.ratio, `primary fill ${fill.text}, dark=${dark}`).toBeGreaterThanOrEqual(4.5);
	}

	// A project card has another background while the pointer is over it.
	await page.goto('/projects');
	const count = page.locator('a[href="/projects/acme"]').getByText('1 warehouse');
	await expect(count).toHaveText('1 warehouse');
	await page.addStyleTag({ content: '* { transition: none !important; }' });
	for (const dark of [false, true]) {
		await page.evaluate((on) => document.documentElement.classList.toggle('dark', on), dark);
		for (const hovered of [false, true]) {
			if (hovered) await count.hover();
			else await page.mouse.move(0, 0);
			const [card] = await ratios('a[href="/projects/acme"] [data-slot="card"] > div:last-child');
			expect(card?.ratio, `card count, dark=${dark}, hovered=${hovered}`).toBeGreaterThanOrEqual(
				4.5,
			);
		}
	}
});

test('a project’s tables are read from its warehouses alone, to the last one past an empty page, and a protected one is marked', async ({
	page,
}) => {
	const others = Array.from({ length: 60 }, (_, i) => `other-wh$x$o${i}`);
	const own = ['acme$a$first', 'acme$a$second', 'acme$z$last', 'db1$existing'];
	await seed(page, {
		'GET /management/v1/tables': {
			tables: [...own, ...others],
			protected: ['acme$a$second'],
			// More than two pages of the warehouse `acme`, so that one of its pages is empty.
			hidden: Array.from({ length: 45 }, (_, i) => `acme$m$h${i}`),
		},
	});
	const asked: URLSearchParams[] = [];
	const answered: { tables: unknown[]; page_token: string | null }[] = [];
	page.on('response', async (res) => {
		const url = new URL(res.url());
		if (!/\/v1\/tables?$/.test(url.pathname)) return;
		asked.push(url.searchParams);
		answered.push(await res.json());
	});
	await page.goto('/projects/acme?tab=tables');
	for (const id of own)
		await expect(page.getByRole('link', { name: id.split('$').at(-1), exact: true })).toBeVisible();
	await expect(page.locator('tbody tr')).toHaveCount(own.length);
	await expect(page.locator('tbody tr').filter({ hasText: 'Protected' })).toHaveCount(1);
	await expect(page.locator('tbody tr').filter({ hasText: 'second' })).toContainText('Protected');
	expect(answered.some((a) => a.tables.length === 0 && a.page_token !== null)).toBe(true);
	expect([...new Set(asked.map((q) => q.get('warehouse')))].sort()).toEqual([
		'(staging)',
		'acme',
		'bronze',
		'db1',
	]);

	// An empty list says that the reader sees none, not that none exists.
	await seed(page, { 'GET /management/v1/tables': { tables: others } });
	await page.reload();
	await expect(page.getByText('No tables visible to you.')).toBeVisible();
});

test('the label filter narrows the tables to those carrying it, in the URL, and says so when none does', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/tables': { tables: ['acme$raw$a', 'acme$raw$b', 'acme$curated$c'] },
	});
	await seedLabelled(page, [
		{ id: 'acme$raw$a', labels: { pii: null, owner: 'data-eng' } },
		{ id: 'acme$curated$c', labels: { owner: 'research' } },
	]);
	await page.goto('/projects/acme?tab=tables');
	const row = (name: string) => page.getByRole('link', { name, exact: true });
	// The table column shows the table's own name, the namespace column its path inside the warehouse. All rows share the
	// warehouse, so it stands once above them.
	await expect(await cellUnder(page, row('a'), 'table')).not.toContainText('›');
	await expect(await cellUnder(page, row('a'), 'namespace')).toHaveText('raw');
	await expect(page.getByTestId('tables-warehouse')).toHaveText('In warehouse acme');
	await expect(page.locator('tbody')).not.toContainText('acme ›');
	await expect(await cellUnder(page, row('a'), 'labels')).toHaveText(/owner=data-eng\s*pii/);
	await expect(await cellUnder(page, row('c'), 'labels')).toHaveText('owner=research');

	await page.getByLabel('Label filter').click();
	await page.getByRole('option', { name: 'pii' }).click();
	await expect(page).toHaveURL(/[?&]label=pii(&|$)/);
	await expect(page.getByRole('link', { name: 'a', exact: true })).toBeVisible();
	await expect(page.getByRole('link', { name: 'b', exact: true })).toHaveCount(0);
	await expect(page.getByRole('link', { name: 'c', exact: true })).toHaveCount(0);

	await page.goto('/projects/acme?tab=tables&label=owner');
	await expect(page.getByRole('link', { name: 'c', exact: true })).toBeVisible();
	await expect(page.getByRole('link', { name: 'a', exact: true })).toBeVisible();
	await expect(page.getByRole('link', { name: 'b', exact: true })).toHaveCount(0);

	await page.goto('/projects/acme?tab=tables&label=gdpr');
	await expect(page.getByText('No table you can see carries the label gdpr.')).toBeVisible();
	await page.getByLabel('Label filter').click();
	await page.getByRole('option', { name: 'any label' }).click();
	await expect(page).not.toHaveURL(/label=/);
	await expect(page.getByRole('link', { name: 'b', exact: true })).toBeVisible();
});

test('the declare form is a dialog with labelled fields: it takes the focus, flags rows it cannot read, and Escape closes it back to its toggle', async ({
	page,
}) => {
	await page.goto('/projects/acme?tab=tables');
	const toggle = page.getByRole('button', { name: 'Declare table' });
	await toggle.click();
	const dialog = page.getByRole('dialog', { name: 'Declare table' });
	await expect(dialog.getByLabel('Namespace')).toBeFocused();
	await dialog.getByLabel('Namespace').fill('db1');
	await dialog.getByLabel('Table name').fill('fresh');
	await dialog.getByLabel('Initial rows').fill('not json');
	await dialog.getByRole('button', { name: 'Create with rows' }).click();
	await expect(dialog.getByLabel('Initial rows')).toHaveAttribute('aria-invalid', 'true');
	await expect(dialog.getByRole('alert')).toContainText('These rows cannot be read');
	await page.keyboard.press('Escape');
	await expect(page.getByRole('dialog')).toHaveCount(0);
	await expect(toggle).toBeFocused();
});

/** Table `t<i>` has `i * 10` rows and `i * 1024` bytes. */
const figureRoutes = (count: number): Record<string, unknown> => {
	const routes: Record<string, unknown> = {};
	for (let i = 1; i <= count; i += 1) {
		const id = `db1%24t${String(i).padStart(2, '0')}`;
		routes[`POST /v1/table/${id}/stats`] = tableStats(i * 10, i * 1024);
		routes[`GET /management/v1/table/${id}/history?limit=1`] = {
			table: decodeURIComponent(id),
			versions: [
				{ version: i, timestamp: `2026-12-${String(i % 28 || 1).padStart(2, '0')}T10:00:00Z` },
			],
		};
	}
	return routes;
};

test('the list shows each table’s rows, size and last change, 25 a page, read for the page shown and sortable by each', async ({
	page,
}) => {
	const ids = Array.from({ length: 30 }, (_, i) => `db1$t${String(i + 1).padStart(2, '0')}`);
	await seed(page, { 'GET /management/v1/tables': { tables: ids }, ...figureRoutes(30) });
	await page.goto('/projects/acme?tab=tables');
	const first = page.getByRole('link', { name: 't01', exact: true });
	await expect(await cellUnder(page, first, 'rows')).toHaveText('10');
	await expect(await cellUnder(page, first, 'size')).toHaveText('1 KiB');
	await expect(await cellUnder(page, first, 'last modified')).toContainText('2026-12-01');
	// Only the sizes of the 25 tables on this page are read.
	await expect(page.locator('tbody tr')).toHaveCount(25);
	await expect(page.getByText('Page 1 of 2')).toBeVisible();
	const statsRead = async () =>
		(await calls(page)).filter((c) => String(c.path).endsWith('/stats')).map((c) => c.path);
	await expect.poll(async () => (await statsRead()).length).toBe(25);
	expect(await statsRead()).not.toContain('/v1/table/db1%24t26/stats');

	// To sort by size the page must read the sizes of the other tables too.
	await page.getByRole('button', { name: 'size', exact: true }).click();
	await page.getByRole('button', { name: 'size', exact: true }).click();
	await expect(page.locator('tbody tr').first()).toContainText('t30');
	await expect(page.locator('tbody tr').first()).toContainText('30 KiB');
	expect(new Set(await statsRead()).size).toBe(30);
});

test('a figure sort over more tables than it reads says so, and the tables it did not read say not read', async ({
	page,
}) => {
	const routes: Record<string, unknown> = {};
	const ids: string[] = [];
	for (let i = 1; i <= 230; i += 1) {
		const name = `t${String(i).padStart(3, '0')}`;
		ids.push(`db1$${name}`);
		routes[`POST /v1/table/db1%24${name}/stats`] = tableStats(i * 10, i * 1024);
		routes[`GET /management/v1/table/db1%24${name}/history?limit=1`] = {
			table: `db1$${name}`,
			versions: [{ version: i, timestamp: '2026-12-01T10:00:00Z' }],
		};
	}
	await seed(page, { 'GET /management/v1/tables': { tables: ids }, ...routes });
	// The answers after `t150` are held back, so the reads for the sort are still running while the reader changes page.
	let release = (): void => {};
	const held = new Promise<void>((resolve) => (release = resolve));
	await page.route(/\/v1\/table\/db1%24t(\d{3})\/stats$/, async (route) => {
		const n = Number(/t(\d{3})\/stats$/.exec(route.request().url())?.[1]);
		if (n > 150) await held;
		await route.continue();
	});
	await page.goto('/projects/acme?tab=tables');
	await page.getByRole('button', { name: 'size', exact: true }).click();
	await expect(page.getByTestId('figure-sort-bound')).toContainText(
		'Sorted by the figures of the first 200 of 230 tables, in name order',
	);
	// The list reads the sizes of a limited number of tables. The 30 after that are not read and sort last.
	for (let p = 1; p < 10; p += 1) await page.getByRole('button', { name: 'Next page' }).click();
	await expect(page.getByText('Page 10 of 10')).toBeVisible();
	await expect(page.getByTestId('figure-sort-reading')).toBeVisible();
	// The list is sorted again, and the reader stays on the same page.
	release();
	await expect(page.getByTestId('figure-sort-reading')).toHaveCount(0);
	await expect(page.getByText('Page 10 of 10')).toBeVisible();
	const last = page.getByRole('link', { name: 't230', exact: true });
	await expect(await cellUnder(page, last, 'size')).toHaveText('not read');
	await expect(await cellUnder(page, last, 'rows')).toHaveText('not read');
	expect((await calls(page)).map((c) => c.path)).not.toContain('/v1/table/db1%24t230/stats');
});

test('a search from a later page shows what it found, on its first page', async ({ page }) => {
	const ids = Array.from({ length: 30 }, (_, i) => `db1$t${String(i + 1).padStart(2, '0')}`);
	await seed(page, { 'GET /management/v1/tables': { tables: ids }, ...figureRoutes(30) });
	await page.goto('/projects/acme?tab=tables');
	await page.getByRole('button', { name: 'Next page' }).click();
	await expect(page.getByText('Page 2 of 2')).toBeVisible();
	await page.getByPlaceholder('Search tables…').fill('t01');
	await expect(page.getByRole('link', { name: 't01', exact: true })).toBeVisible();
	await expect(page.getByText('Page 1 of 1')).toBeVisible();
});
