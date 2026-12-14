import { expect, test, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { cellUnder } from '../table-cell';

// Hermetic /namespaces coverage (#64 + the #85 drop lifecycle + the create): the page lists each
// warehouse's namespaces through the spec's ListNamespaces (the root's children are the warehouses,
// a warehouse's its namespaces) and counts their tables from the catalog table list. Every id opens
// with its warehouse (`acme-wh$bronze$events`). The list, the create and the drop are data functions
// in `*.api.ts`, run in the browser with the signed-in session's bearer, so the catalog is seeded on
// the mock and the writes asserted through its per-bearer ledger.

type Body = Record<string, unknown>;

const ALL_TABLES = {
	tables: ['acme-wh$bronze$events', 'acme-wh$gold$catalog', 'acme-wh$gold$metrics'],
};
/** The post-drop world a successful cascade drop of `acme-wh$bronze` leaves behind. */
const AFTER_DROP = { tables: ['acme-wh$gold$catalog', 'acme-wh$gold$metrics'] };
/** The warehouse's own listing: its namespace NAMES, `silver` among them though it holds no table. */
const LISTED = { namespaces: ['bronze', 'gold', 'silver'] };
const AFTER_DROP_LISTED = { namespaces: ['gold', 'silver'] };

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

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await seed(page, {
		'GET /v1/table': ALL_TABLES,
		'GET /v1/namespace/%24/list': { namespaces: ['acme-wh'] },
		'GET /v1/namespace/acme-wh/list': LISTED,
		'POST /v1/namespace/acme-wh%24bronze/drop': {},
		'POST /v1/namespace/acme-wh%24gold/drop': {},
		'GET /management/v1/projects': {
			projects: [{ project: 'acme', warehouses: [{ id: 'acme-wh' }] }],
		},
		'GET /management/v1/warehouses': {
			warehouses: [
				{
					id: 'acme-wh',
					project: 'acme',
					bucket: 'acme-wh-bucket',
					root_uri: 's3://acme-wh-bucket',
					created_at: '2026-07-01T00:00:00Z',
					status: 'active',
				},
			],
		},
	});
	// The labels the namespaces carry (ADR 0211), in the mock's label store.
	await page.request.post(`${MOCK_CATALOG}/__mock/labels`, {
		data: {
			bearer: token,
			definitions: [
				{ project: 'acme', name: 'raw', scope: ['namespace'], kind: 'marker' },
				{
					project: 'acme',
					name: 'owner',
					scope: ['namespace'],
					kind: 'enumerated',
					allowed_values: ['data-eng', 'research'],
				},
			],
			objects: [
				{ kind: 'namespace', id: 'acme-wh$bronze', project: 'acme', labels: { raw: null } },
				{ kind: 'namespace', id: 'acme-wh$gold', project: 'acme', labels: { owner: 'research' } },
			],
		},
	});
});

/** A namespace's row link, by its whole id, which the list names by its path inside its warehouse:
 *  the warehouse column beside it names the warehouse. */
const nsLink = (page: Page, id: string) =>
	page.getByRole('cell').getByRole('link', {
		name: id.split('$').slice(1).join(' › '),
		exact: true,
	});

test('lists one sortable row per namespace with table counts and the labels each carries', async ({
	page,
}) => {
	await page.goto('/projects/acme?tab=namespaces');
	await expect(page.getByRole('heading', { name: 'Namespaces' })).toBeVisible();
	// One DataTable row per namespace (goal cond 4), derived from the registry ids the browser
	// read from the catalog with this test's own bearer.
	const bronze = page.locator('tr', { has: nsLink(page, 'acme-wh$bronze') });
	// Each cell says its thing once: the namespace column the path inside the warehouse, the warehouse
	// column the warehouse.
	await expect(
		await cellUnder(page, nsLink(page, 'acme-wh$bronze'), 'namespace'),
	).not.toContainText('acme-wh ›');
	await expect(bronze).toContainText('1');
	await expect(bronze.locator('[data-slot="label-chips"]')).toHaveText('raw'); // a marker: its name
	await expect(bronze).toContainText('acme-wh'); // its warehouse, read off its id
	const gold = page.locator('tr', { has: nsLink(page, 'acme-wh$gold') });
	await expect(gold).toContainText('2');
	await expect(gold.locator('[data-slot="label-chips"]')).toHaveText('owner=research');
	// A namespace that holds no table is listed by its warehouse, so it has a row all the same (#66).
	const silver = page.locator('tr', { has: nsLink(page, 'acme-wh$silver') });
	await expect(silver).toContainText('0');
	// the name links into the namespace detail view
	await expect(nsLink(page, 'acme-wh$bronze')).toHaveAttribute(
		'href',
		'/projects/acme/namespaces/acme-wh%24bronze',
	);
	// the text search narrows the rows
	await page.getByPlaceholder('Search namespaces…').fill('bronze');
	await expect(nsLink(page, 'acme-wh$gold')).toHaveCount(0);
	await expect(nsLink(page, 'acme-wh$bronze')).toBeVisible();
});

test('the label filter narrows the namespaces to those carrying it, in the URL', async ({
	page,
}) => {
	await page.goto('/projects/acme?tab=namespaces');
	await expect(nsLink(page, 'acme-wh$bronze')).toBeVisible();
	await page.getByLabel('Label filter').click();
	await page.getByRole('option', { name: 'owner' }).click();
	await expect(page).toHaveURL(/[?&]label=owner(&|$)/);
	await expect(nsLink(page, 'acme-wh$gold')).toBeVisible();
	await expect(nsLink(page, 'acme-wh$bronze')).toHaveCount(0);
	await expect(nsLink(page, 'acme-wh$silver')).toHaveCount(0);
});

test('New namespace creates one in the chosen warehouse through the spec door, and lists it', async ({
	page,
}) => {
	// The create is the spec's CreateNamespace on `<warehouse>$<name>`, mode Create, so a name already
	// there is refused rather than kept; the warehouse's listing re-reads in the same flight.
	await seed(page, { 'POST /v1/namespace/acme-wh%24raw/create': { properties: {} } });
	await page.goto('/projects/acme?tab=namespaces');
	await page.getByRole('button', { name: 'New namespace' }).click();
	const form = page.getByRole('form', { name: 'Create namespace' });
	// The form says why Create waits, and a name holding the delimiter is no name of its own.
	await expect(form.locator('#create-hint')).toHaveText('Creating needs a warehouse and a name.');
	await form.getByLabel('Warehouse').click();
	await page.getByRole('option', { name: 'acme-wh', exact: true }).click();
	await form.getByRole('textbox', { name: 'Name' }).fill('a$b');
	await expect(form.getByRole('textbox', { name: 'Name' })).toHaveAttribute('aria-invalid', 'true');
	await expect(form.getByRole('alert')).toContainText('A name holds no $');
	await form.getByRole('textbox', { name: 'Name' }).fill('raw');
	await seed(page, {
		'GET /v1/namespace/acme-wh/list': { namespaces: ['bronze', 'gold', 'raw', 'silver'] },
	});
	await form.getByRole('button', { name: 'Create' }).click();

	await expect
		.poll(async () => await callTo(page, '/v1/namespace/acme-wh%24raw/create'))
		.toMatchObject({ method: 'POST', body: { mode: 'Create' } });
	await expect(page.getByRole('dialog')).toHaveCount(0);
	await expect(page.getByRole('status').filter({ hasText: 'created' })).toContainText(
		'namespace acme-wh$raw created',
	);
	await expect(nsLink(page, 'acme-wh$raw')).toBeVisible();
});

test('drop confirms via the AlertDialog, posts the cascade behavior, and the row disappears', async ({
	page,
}) => {
	await page.goto('/projects/acme?tab=namespaces');
	await expect(nsLink(page, 'acme-wh$bronze')).toBeVisible();
	// The post-drop catalog, staged BEFORE the write: the drop refreshes the list in the same flight,
	// so what the page re-renders from is the catalog's answer, never a local splice.
	await seed(page, {
		'GET /v1/table': AFTER_DROP,
		'GET /v1/namespace/acme-wh/list': AFTER_DROP_LISTED,
	});
	await page.getByRole('button', { name: 'Drop namespace acme-wh$bronze', exact: true }).click();
	// The confirm is the portalled design-system AlertDialog — drive it by role, not the trigger row.
	const dialog = page.getByRole('alertdialog');
	await expect(dialog).toContainText('Drop namespace acme-wh$bronze');
	await dialog.getByRole('checkbox').check(); // Cascade — bronze holds a table, Restrict would refuse
	await dialog.getByRole('button', { name: 'Drop', exact: true }).click();
	// Poll (don't race the ledger) — the cascade choice is a BODY field, not a query param.
	await expect
		.poll(async () => await callTo(page, '/v1/namespace/acme-wh%24bronze/drop'))
		.toMatchObject({ method: 'POST', body: { behavior: 'Cascade' } });
	// The dialog must CLOSE after the drop — a still-open dialog keeps the destructive action armed for a
	// second confirm-free fire (audit: major).
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	// The success re-load renders the post-drop catalog: bronze gone, gold intact.
	await expect(nsLink(page, 'acme-wh$bronze')).toHaveCount(0);
	await expect(nsLink(page, 'acme-wh$gold')).toBeVisible();
	await expect(page.getByRole('status').filter({ hasText: 'dropped' })).toContainText(
		'namespace acme-wh$bronze dropped (cascade)',
	);
});

test('an unticked confirm posts Restrict — the default must never silently cascade', async ({
	page,
}) => {
	await page.goto('/projects/acme?tab=namespaces');
	await page.getByRole('button', { name: 'Drop namespace acme-wh$gold', exact: true }).click();
	const dialog = page.getByRole('alertdialog');
	await expect(dialog).toContainText('Drop namespace acme-wh$gold');
	// Leave the cascade checkbox UNTICKED: the wire contract must carry Restrict (refuse-on-non-empty) —
	// this pins the default so a mapping inversion can't silently cascade-destroy a namespace.
	await dialog.getByRole('button', { name: 'Drop', exact: true }).click();
	await expect
		.poll(async () => await callTo(page, '/v1/namespace/acme-wh%24gold/drop'))
		.toMatchObject({ method: 'POST', body: { behavior: 'Restrict' } });
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
});

test('cancelling the confirm never posts the drop', async ({ page }) => {
	await page.goto('/projects/acme?tab=namespaces');
	await page.getByRole('button', { name: 'Drop namespace acme-wh$gold', exact: true }).click();
	await page.getByRole('alertdialog').getByRole('button', { name: 'Cancel' }).click();
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
	expect(await callTo(page, '/v1/namespace/acme-wh%24gold/drop')).toBeUndefined();
	await expect(nsLink(page, 'acme-wh$gold')).toBeVisible();
});

test('a row offers its drop, and the header New namespace, only where the reader may, the page judged in one batch', async ({
	page,
}) => {
	await page.request.post(`${MOCK_CATALOG}/__mock/permissions`, {
		data: {
			bearer: token,
			deny: ['namespace acme-wh$bronze can_delete', 'warehouse acme-wh can_create_namespace'],
		},
	});
	await page.goto('/projects/acme?tab=namespaces');
	const bronze = page.locator('tr', { has: nsLink(page, 'acme-wh$bronze') });
	const gold = page.locator('tr', { has: nsLink(page, 'acme-wh$gold') });
	await expect(gold.getByRole('button', { name: 'Drop namespace acme-wh$gold' })).toBeVisible();
	await expect(bronze).toBeVisible();
	await expect(bronze.getByRole('button', { name: /^Drop namespace/ })).toHaveCount(0);
	await expect(page.getByRole('button', { name: 'New namespace' })).toHaveCount(0);
	const judged = (await calls(page)).filter(
		(c) => c.path === '/management/v1/access/my-permissions',
	);
	expect(judged).toHaveLength(1);
	expect(judged[0]?.body).toEqual({
		items: [
			{ kind: 'warehouse', id: 'acme-wh', relations: ['can_create_namespace'] },
			...['acme-wh$bronze', 'acme-wh$gold', 'acme-wh$silver'].map((id) => ({
				kind: 'namespace',
				id,
				relations: ['can_delete'],
			})),
		],
	});
});

test('a 403 drop surfaces the forbidden state and keeps the namespace listed', async ({ page }) => {
	// Deny the drop like the catalog's FGA gate (the modify level's can_delete) does for a non-owner.
	await seed(page, {
		'POST /v1/namespace/acme-wh%24gold/drop': { status: 403, body: { detail: 'forbidden' } },
	});
	await page.goto('/projects/acme?tab=namespaces');
	await page.getByRole('button', { name: 'Drop namespace acme-wh$gold', exact: true }).click();
	await page.getByRole('alertdialog').getByRole('button', { name: 'Drop', exact: true }).click();
	await expect(page.getByRole('alert').filter({ hasText: 'Denied' })).toContainText(
		'Denied: dropping acme-wh$gold needs the modify access level (can_delete).',
	);
	await expect(nsLink(page, 'acme-wh$gold')).toBeVisible();
});

test('a warehouse whose listing failed says so — it never reads as "no namespaces" (#86)', async ({
	page,
}) => {
	// THE point of #86: this page seeds its rows from each warehouse's listing so an empty namespace
	// is visible (#83), and a listing that could not answer must degrade LOUDLY, never into an empty
	// array — #66's exact shape, an invisible namespace with nothing said. A deactivated warehouse
	// answers its listing 403, and that is said by name too.
	await seed(page, {
		'GET /v1/namespace/acme-wh/list': { status: 403, body: { detail: 'warehouse deactivated' } },
	});
	await page.goto('/projects/acme?tab=namespaces');
	await expect(page.getByTestId('namespaces-partial')).toContainText(
		'The namespaces of warehouse acme-wh could not be listed',
	);
	await expect(page.getByTestId('namespaces-partial')).toContainText('warehouse deactivated');
	// …and the table-derived rows still render, because the degrade is PARTIAL, not a blank page:
	// what is lost is only the empty namespaces, which is exactly what the banner says.
	await expect(nsLink(page, 'acme-wh$bronze')).toBeVisible();
	await expect(nsLink(page, 'acme-wh$silver')).toHaveCount(0);
});
