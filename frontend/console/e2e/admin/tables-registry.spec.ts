import { expect, test, type Page } from '@playwright/test';
import { contrastRatios } from '../contrast';
import { tableFromIPC, Type } from 'apache-arrow';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { cellUnder } from '../table-cell';

// Hermetic /tables registry coverage (#85 declare): declare_table is the browser-shaped create — a
// JSON body (no Arrow payload) POSTed to /v1/table/{ns}${name}/declare, after which the registry
// re-lists and shows the reserved row.
//
// The list and the declare are seeded on, and asserted through, the mock catalog's per-bearer ledger,
// including the %24-encoded id and the EMPTY body when no location is given.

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

/** The project `acme` the caller is a member of, owning the warehouse `acme`, and the labels its
 *  tables carry (ADR 0211), in the mock's label store. */
const seedLabelled = async (
	page: Page,
	objects: { id: string; labels: Record<string, string | null> }[],
): Promise<void> => {
	await seed(page, {
		'GET /management/v1/projects': {
			projects: [{ project: 'acme', warehouses: [{ id: 'acme' }] }],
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
	await seed(page, { 'GET /v1/table': { tables: ['db1$existing'] } });
});

test('declare-table posts a JSON body (no Arrow) and the registry re-lists the new row (#85)', async ({
	page,
}) => {
	await page.goto('/projects/acme?tab=tables');
	await expect(page.getByRole('link', { name: 'existing', exact: true })).toBeVisible();
	// The post-declare world: the catalog answers the create, and the registry it re-lists now carries
	// the reserved id. Seeded before the click because the page re-lists in the same flight.
	await seed(page, {
		'GET /v1/table': { tables: ['db1$existing', 'db1$fresh'] },
		'POST /v1/table/db1%24fresh/declare': { location: 's3://lance-catalog/db1$fresh' },
	});
	await page.getByRole('button', { name: 'Declare table' }).click();
	await page.getByLabel('Namespace').fill('db1');
	await page.getByLabel('Table name').fill('fresh');
	// location left empty — the catalog picks; the wire body must then be EMPTY, not {location: ""}
	await page.getByRole('button', { name: 'Declare', exact: true }).click();
	// The exact wire contract, %24-encoded id included — poll, don't race the request.
	await expect
		.poll(() => callTo(page, '/v1/table/db1%24fresh/declare'))
		.toEqual({ method: 'POST', path: '/v1/table/db1%24fresh/declare', body: {} });
	await expect(page.getByRole('status').filter({ hasText: 'declared db1$fresh' })).toContainText(
		'declared db1$fresh @ s3://lance-catalog/db1$fresh',
	);
	// the success re-load renders the post-declare registry: the reserved row is listed
	await expect(page.getByRole('link', { name: 'fresh', exact: true })).toBeVisible();
});

test('declare with a location carries it on the wire (#85)', async ({ page }) => {
	await page.goto('/projects/acme?tab=tables');
	// Hydration guard (same as the first declare test): clicking the toggle before Svelte attaches the
	// handler is a silent no-op and the form never opens.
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

test('a 403 declare renders the create-denied state and adds no row (#85)', async ({ page }) => {
	// Deny like the catalog's FGA gate (can_create_table on the parent namespace) does for a non-writer.
	await seed(page, {
		'POST /v1/table/db1%24fresh/declare': { status: 403, body: { detail: 'forbidden' } },
	});
	await page.goto('/projects/acme?tab=tables');
	// Hydration guard — see the location test above.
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

// --- the other half of the form: create WITH data (the dead end's exit) ---
//
// A bare declare reserves an id and writes nothing, and the append door (`/insert`) opens a table's
// dataset to coerce the batch — so it 404s for exactly the table that was just declared. The rows
// field routes the same submit through the catalog's create door instead, which lands the first data
// version into a declared-only table's already-reserved location. Without it, "Declare table" was a
// one-way street.

test('rows in the form send the CREATE door an Arrow body, not the declare door', async ({
	page,
}) => {
	await page.goto('/projects/acme?tab=tables');
	// Hydration guard — see the location test above.
	await expect(page.getByRole('link', { name: 'existing', exact: true })).toBeVisible();
	await seed(page, {
		'GET /v1/table': { tables: ['db1$existing', 'db1$fresh'] },
		'POST /v1/table/db1%24fresh/create': { version: 1 },
	});
	await page.getByRole('button', { name: 'Declare table' }).click();
	await page.getByLabel('Namespace').fill('db1');
	await page.getByLabel('Table name').fill('fresh');
	await page.getByLabel('Initial rows').fill('[{ "id": 1, "name": "a" }]');
	const sent = page.waitForRequest((req) => req.url().endsWith('/v1/table/db1%24fresh/create'));
	// The submit RENAMES itself once rows are present — one form, two doors, no hidden mode switch.
	await page.getByRole('button', { name: 'Create with rows', exact: true }).click();
	// The rows become the table's schema, so a whole JSON number is written as an integer column.
	const bytes = (await sent).postDataBuffer();
	if (bytes === null) throw new Error('the create carried no body');
	const id = tableFromIPC(bytes).schema.fields.find((f) => f.name === 'id');
	expect(id?.typeId).toBe(Type.Int);
	expect(String(id?.type)).toBe('Int64');

	// `body: null` is the assertion, not a gap: the mock records a JSON body or nothing, and this
	// payload is Arrow IPC — the create door takes the rows as bytes, so a JSON body here would mean
	// the rows were sent in the wrong encoding.
	await expect
		.poll(() => callTo(page, '/v1/table/db1%24fresh/create'))
		.toEqual({ method: 'POST', path: '/v1/table/db1%24fresh/create', body: null });
	await expect(await callTo(page, '/v1/table/db1%24fresh/declare')).toBeUndefined();
	await expect(page.getByRole('status').filter({ hasText: 'Created db1$fresh' })).toContainText(
		'Created db1$fresh with 1 row.',
	);
	// The re-list, and it is load-bearing: this write sends Arrow bytes outside the `command` builder, so
	// nothing refreshes the `fetchTables` query the way the declare COMMAND does. Without the explicit
	// refresh in the component this assertion fails until the live cursor happens to tick, which reads
	// as a flake rather than a failure.
	await expect(page.getByRole('link', { name: 'fresh', exact: true })).toBeVisible();
});

test('a bare declare says the reserved id holds no data yet', async ({ page }) => {
	// The dead end was not only missing a door — it was silent about being a dead end, and "declared
	// db1$fresh" read as "the table is ready" right before its detail page 404'd.
	await page.goto('/projects/acme?tab=tables');
	await expect(page.getByRole('link', { name: 'existing', exact: true })).toBeVisible();
	await seed(page, { 'POST /v1/table/db1%24fresh/declare': { location: 's3://x' } });
	await page.getByRole('button', { name: 'Declare table' }).click();
	await page.getByLabel('Namespace').fill('db1');
	await page.getByLabel('Table name').fill('fresh');
	await page.getByRole('button', { name: 'Declare', exact: true }).click();

	const declared = page.getByRole('status').filter({ hasText: 'declared db1$fresh' });
	await expect(declared).toContainText('no data yet');
	await expect(declared).toContainText('appending rows to it is refused');
});

test('a namespace named like a route group links to its own page, not the list', async ({
	page,
}) => {
	// The catalog takes `(staging)` as a name, and a pathname given to resolve() loses a segment shaped
	// like a route group: the row's links must still name the namespace and the table.
	await seed(page, { 'GET /v1/table': { tables: ['(staging)$pages'] } });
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
	await seed(page, { 'GET /v1/table': { tables: ['acme$raw$a', 'acme$raw$b', 'acme$curated$c'] } });
	await seedLabelled(page, [
		{ id: 'acme$raw$a', labels: { pii: null } },
		{ id: 'acme$curated$c', labels: { owner: 'data-eng' } },
	]);
	await page.goto('/projects/acme?tab=tables');
	await expect(page.getByText('owner=data-eng')).toBeVisible();
	// Each paint is read at once, not part way through a colour transition (a badge transitions its
	// colour when the mode flips).
	await page.addStyleTag({ content: '* { transition: none !important; }' });
	// A primary fill as a selected toggle or a default button paints it, beside the account avatar's.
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

	// A project card's count, at rest and hovered (the card paints --accent then), in both modes.
	await page.goto('/projects');
	const count = page.locator('a[href="/projects/acme"]').getByText('1 warehouse');
	await expect(count).toHaveText('1 warehouse');
	// The hovered paint is read at once, not part way through the card's colour transition.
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

test('an empty registry says no table is visible to the reader, not that none exists', async ({
	page,
}) => {
	await seed(page, { 'GET /v1/table': { tables: [] } });
	await page.goto('/projects/acme?tab=tables');
	await expect(page.getByText('No tables visible to you.')).toBeVisible();
});

test('the label filter narrows the tables to those carrying it, in the URL, and says so when none does', async ({
	page,
}) => {
	await seed(page, { 'GET /v1/table': { tables: ['acme$raw$a', 'acme$raw$b', 'acme$curated$c'] } });
	await seedLabelled(page, [
		{ id: 'acme$raw$a', labels: { pii: null, owner: 'data-eng' } },
		{ id: 'acme$curated$c', labels: { owner: 'research' } },
	]);
	await page.goto('/projects/acme?tab=tables');
	const row = (name: string) => page.getByRole('link', { name, exact: true });
	// Each cell says its thing once: the table column the table's own name, the namespace column its
	// path inside the warehouse, which every row shares and the list names once above the rows.
	await expect(await cellUnder(page, row('a'), 'table')).not.toContainText('›');
	await expect(await cellUnder(page, row('a'), 'namespace')).toHaveText('raw');
	await expect(page.getByTestId('tables-warehouse')).toHaveText('In warehouse acme');
	await expect(page.locator('tbody')).not.toContainText('acme ›');
	// Each row's labels, as chips: a marker by its name, a valued label as name=value.
	await expect(await cellUnder(page, row('a'), 'labels')).toHaveText(/owner=data-eng\s*pii/);
	await expect(await cellUnder(page, row('c'), 'labels')).toHaveText('owner=research');

	await page.getByLabel('Label filter').click();
	await page.getByRole('option', { name: 'pii' }).click();
	await expect(page).toHaveURL(/[?&]label=pii(&|$)/);
	await expect(page.getByRole('link', { name: 'a', exact: true })).toBeVisible();
	await expect(page.getByRole('link', { name: 'b', exact: true })).toHaveCount(0);
	await expect(page.getByRole('link', { name: 'c', exact: true })).toHaveCount(0);

	// The filter survives a reload, with the project filter beside it.
	await page.goto('/projects/acme?tab=tables&label=owner');
	await expect(page.getByRole('link', { name: 'c', exact: true })).toBeVisible();
	await expect(page.getByRole('link', { name: 'a', exact: true })).toBeVisible();
	await expect(page.getByRole('link', { name: 'b', exact: true })).toHaveCount(0);

	// A label nothing the caller can see carries is said in plain words, not an empty table.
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
	// Rows that cannot be read are said on their own field, which is marked invalid.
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

/** `count` tables in `db1`, each with its stats and its newest commit seeded: table `t<i>` holds
 *  `i * 10` rows and `i * 1024` bytes. */
const figureRoutes = (count: number): Record<string, unknown> => {
	const routes: Record<string, unknown> = {};
	for (let i = 1; i <= count; i += 1) {
		const id = `db1%24t${String(i).padStart(2, '0')}`;
		routes[`POST /v1/table/${id}/stats`] = { num_rows: i * 10, total_bytes: i * 1024 };
		routes[`GET /management/v1/table/${id}/history?limit=1`] = {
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
	await seed(page, { 'GET /v1/table': { tables: ids }, ...figureRoutes(30) });
	await page.goto('/projects/acme?tab=tables');
	const first = page.getByRole('link', { name: 't01', exact: true });
	await expect(await cellUnder(page, first, 'rows')).toHaveText('10');
	await expect(await cellUnder(page, first, 'size')).toHaveText('1 KiB');
	await expect(await cellUnder(page, first, 'last modified')).toContainText('2026-12-01');
	// 25 a page, and only the page's tables are read: no figure of t26..t30 was asked.
	await expect(page.locator('tbody tr')).toHaveCount(25);
	await expect(page.getByText('Page 1 of 2')).toBeVisible();
	const statsRead = async () =>
		(await calls(page)).filter((c) => String(c.path).endsWith('/stats')).map((c) => c.path);
	await expect.poll(async () => (await statsRead()).length).toBe(25);
	expect(await statsRead()).not.toContain('/v1/table/db1%24t26/stats');

	// A sort by size reads the rest (the figures are no listing's) and puts the largest first.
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
		routes[`POST /v1/table/db1%24${name}/stats`] = { num_rows: i * 10, total_bytes: i * 1024 };
		routes[`GET /management/v1/table/db1%24${name}/history?limit=1`] = {
			versions: [{ version: i, timestamp: '2026-12-01T10:00:00Z' }],
		};
	}
	await seed(page, { 'GET /v1/table': { tables: ids }, ...routes });
	// The figures past t150 are held, so the reader pages while the sort's reads are still out.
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
	// the bound is the list's own: the 30 past it are never asked, and they sort last
	for (let p = 1; p < 10; p += 1) await page.getByRole('button', { name: 'Next page' }).click();
	await expect(page.getByText('Page 10 of 10')).toBeVisible();
	await expect(page.getByTestId('figure-sort-reading')).toBeVisible();
	// the answers landing re-sort the list, and the reader stays on the page they chose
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
	await seed(page, { 'GET /v1/table': { tables: ids }, ...figureRoutes(30) });
	await page.goto('/projects/acme?tab=tables');
	await page.getByRole('button', { name: 'Next page' }).click();
	await expect(page.getByText('Page 2 of 2')).toBeVisible();
	await page.getByPlaceholder('Search tables…').fill('t01');
	await expect(page.getByRole('link', { name: 't01', exact: true })).toBeVisible();
	await expect(page.getByText('Page 1 of 1')).toBeVisible();
});
