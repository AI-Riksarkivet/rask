import { expect, test, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { cellUnder } from '../table-cell';
import { MOCK_CATALOG } from './ports';
import { warehouse } from '../warehouse';

// What the lists of a project share: a click on a row opens its page, and the address holds what the list is narrowed to.

// The only read that a table's page cannot do without. The others may answer 404.
const DESCRIBE = {
	version: 1,
	schema: { fields: [{ name: 'id', type: { type: 'int64' }, nullable: false }] },
};
const describeKey = (table: string) =>
	`POST /v1/table/${encodeURIComponent(table)}/describe?load_detailed_metadata=true&with_table_uri=true`;

let token: string;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await seed(page, {
		'GET /management/v1/tables': {
			tables: ['db1$t', 'bronze$events', 'acme$gold$catalog', 'acme$raw$orders'],
		},
		[describeKey('bronze$events')]: DESCRIBE,
		[describeKey('db1$t')]: DESCRIBE,
		[describeKey('acme$gold$catalog')]: DESCRIBE,
	});
});

for (const { list, search, row, empty, count, opens } of [
	{
		list: 'warehouses',
		search: 'bron',
		row: 'bronze',
		empty: 'Dropped things',
		count: '1 of 4 warehouses',
		opens: '/projects/acme/warehouses/bronze',
	},
	{
		list: 'namespaces',
		search: 'gol',
		row: 'gold',
		empty: 'Labels',
		count: '1 of 2 namespaces',
		opens: '/projects/acme/namespaces/acme%24gold',
	},
	{
		list: 'tables',
		search: 'cat',
		row: 'catalog',
		empty: 'Labels',
		count: '1 of 4 tables',
		opens: '/projects/acme/tables/acme%24gold%24catalog',
	},
]) {
	test(`a click on a row of the ${list} opens its page, and Back brings the list back as it was searched`, async ({
		page,
	}) => {
		await page.goto(`/projects/acme/${list}`);
		const link = page.getByRole('cell').getByRole('link', { name: row, exact: true });
		await expect(link).toBeVisible();
		const field = page.getByPlaceholder(`Search ${list}…`);
		await field.fill(search);
		await expect(page.getByTestId('list-count')).toHaveText(count);
		// The cell holds no link.
		await (await cellUnder(page, link, empty)).click();
		await expect(page).toHaveURL(opens);
		await expect(page.getByRole('dialog')).toHaveCount(0);

		await page.goBack();
		await expect(page).toHaveURL(`/projects/acme/${list}?q=${search}`);
		await expect(field).toHaveValue(search);
		await expect(page.getByTestId('list-count')).toHaveText(count);
	});
}

test('the text of a row can be selected, and neither that nor a click with Control held opens the row', async ({
	page,
}) => {
	await page.goto('/projects/acme/warehouses');
	const bucket = await cellUnder(
		page,
		page.getByRole('cell').getByRole('link', { name: 'bronze', exact: true }),
		'Bucket',
	);
	await bucket.click();
	await expect(page).toHaveURL('/projects/acme/warehouses/bronze');
	await page.goBack();
	const opened: string[] = [];
	page.on('framenavigated', (frame) => opened.push(new URL(frame.url()).pathname));
	/** The row's page is loaded by now, so it would open before a menu does. */
	const nothingOpens = async (): Promise<void> => {
		await page.getByTestId('project-switcher').click();
		await expect(page.getByRole('menu')).toBeVisible();
		expect(opened).toEqual([]);
		await page.keyboard.press('Escape');
		await expect(page.getByRole('menu')).toHaveCount(0);
	};

	await bucket.click({ modifiers: ['Control'] });
	await nothingOpens();

	const { x, y, width, height } = (await bucket.boundingBox())!;
	await page.mouse.move(x + 2, y + height / 2);
	await page.mouse.down();
	await page.mouse.move(x + width - 2, y + height / 2, { steps: 5 });
	await page.mouse.up();
	expect(await page.evaluate(() => getSelection()?.toString().trim())).toBe('bronze');
	await nothingOpens();
});

test('a search typed just before the reader goes elsewhere does not keep them on the list', async ({
	page,
}) => {
	await page.clock.install();
	await page.goto('/projects/acme/tables');
	await expect(page.getByTestId('list-count')).toHaveText('4 tables');
	// The page they go to is slow to load, and the pause after which a search is taken ends meanwhile.
	let load = (): void => {};
	const held = new Promise<void>((resolve) => (load = resolve));
	await page.route('**/_app/immutable/**', async (route) => {
		await held;
		await route.continue();
	});
	await page.clock.pauseAt(Date.now() + 10_000);
	await page.getByPlaceholder('Search tables…').fill('cat');
	const pages = page.getByRole('navigation', { name: 'Pages' });
	await pages.getByRole('link', { name: 'Overview', exact: true }).click();
	await page.clock.runFor(1000);
	load();
	await page.clock.resume();
	await expect(page).toHaveURL('/projects/acme');
});

test('an in-cell table link navigates in the app, with no page load', async ({ page }) => {
	await page.goto('/projects/acme/tables');
	// Signing in loads pages too, so the count starts when the list is shown.
	const link = page.getByRole('link', { name: 't', exact: true });
	await expect(link).toBeVisible();
	// The link must not load a new page, which would lose the sign-in held in memory. The address does not show it, because
	// the mock issuer signs the reader in again at once.
	const loads: string[] = [];
	page.on('request', (request) => {
		if (request.resourceType() === 'document') loads.push(request.url());
	});
	await link.click();
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/db1%24t$/);
	expect(loads).toEqual([]);
});

/** What a label filter offers: `pii` on a table and a namespace, `owner` with a value on another. The reader sees another
 *  project too, whose label no list of this one offers. */
const seedLabels = async (page: Page): Promise<void> => {
	await seed(page, {
		'GET /management/v1/projects': {
			projects: [
				{ project: 'acme', warehouses: [warehouse('acme')], admins: [] },
				{ project: 'other', warehouses: [], admins: [] },
			],
		},
	});
	await page.request.post(`${MOCK_CATALOG}/__mock/labels`, {
		data: {
			bearer: token,
			definitions: [
				{ project: 'acme', name: 'pii', scope: ['table', 'namespace'], kind: 'marker' },
				{ project: 'acme', name: 'owner', scope: ['table', 'namespace'], kind: 'free_text' },
			],
			objects: [
				{ kind: 'table', id: 'acme$raw$a', project: 'acme', labels: { pii: null, owner: 'eng' } },
				{ kind: 'table', id: 'acme$gold$c', project: 'acme', labels: { owner: 'research' } },
				{ kind: 'namespace', id: 'acme$raw', project: 'acme', labels: { pii: null } },
				{ kind: 'namespace', id: 'acme$gold', project: 'acme', labels: { owner: 'research' } },
				{ kind: 'table', id: 'other$raw$d', project: 'other', labels: { secret: null } },
			],
		},
	});
};

test('the filters behind one button narrow the tables by label and namespace, and each pick can be taken away', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/tables': { tables: ['acme$raw$a', 'acme$raw$b', 'acme$gold$c'] },
	});
	await seedLabels(page);
	await page.goto('/projects/acme/tables');
	const row = (name: string) => page.getByRole('cell').getByRole('link', { name, exact: true });
	await expect(row('b')).toBeVisible();
	await expect(await cellUnder(page, row('a'), 'Namespace')).toHaveText('raw');
	await expect(await cellUnder(page, row('a'), 'Labels')).toHaveText(/owner=eng\s*pii/);
	const filter = page.getByRole('button', { name: 'Filter', exact: true });
	const menu = page.getByRole('dialog', { name: 'Filter' });

	await filter.click();
	const labels = menu.getByRole('group', { name: 'Label' });
	await expect(labels.getByRole('checkbox')).toHaveCount(2);
	await labels.getByRole('checkbox', { name: 'pii' }).click();
	await expect(page).toHaveURL(/[?&]label=pii(&|$)/);
	await expect(row('a')).toBeVisible();
	await expect(row('b')).toHaveCount(0);
	await expect(row('c')).toHaveCount(0);
	// Two picks of one filter widen it; a pick of another narrows it.
	await labels.getByRole('checkbox', { name: 'owner' }).click();
	await expect(row('c')).toBeVisible();
	await menu
		.getByRole('group', { name: 'Namespace' })
		.getByRole('checkbox', { name: 'raw' })
		.click();
	await expect(row('c')).toHaveCount(0);
	await expect(page.getByTestId('list-count')).toHaveText('1 of 3 tables');
	await page.keyboard.press('Escape');

	const chips = page.getByRole('list', { name: 'Filters' }).getByRole('listitem');
	await expect(chips).toHaveCount(3);
	await page.getByRole('button', { name: 'Remove Namespace: raw' }).click();
	await expect(row('c')).toBeVisible();
	await page.getByRole('button', { name: 'Clear all' }).click();
	await expect(page).toHaveURL('/projects/acme/tables');
	await expect(row('b')).toBeVisible();

	// How many carry a label is not known while the labels are read.
	let answer = (): void => {};
	const held = new Promise<void>((resolve) => (answer = resolve));
	await page.route('**/labels/objects*', async (route) => {
		await held;
		await route.continue();
	});
	await page.goto('/projects/acme/tables?label=owner');
	await filter.click();
	await expect(menu.getByRole('checkbox', { name: 'gold' })).toBeVisible();
	await expect(page.getByTestId('list-count')).toHaveCount(0);
	answer();
	await expect(page.getByTestId('list-count')).toHaveText('2 of 3 tables');

	// From an old link, for a label that nothing carries and a namespace that has lost its tables.
	await seed(page, { 'GET /management/v1/tables': { tables: ['acme$gold$c'] } });
	await page.goto('/projects/acme/tables?label=gdpr&namespace=acme%24raw');
	await expect(
		page.getByText('No table you can see in the namespaces picked carries the label gdpr.'),
	).toBeVisible();
	await expect(chips).toHaveText(['Label: gdpr', 'Namespace: raw']);
	await page.getByRole('button', { name: 'Remove Label: gdpr' }).click();
	await page.getByRole('button', { name: 'Remove Namespace: raw' }).click();
	await expect(row('c')).toBeVisible();
});

test('the namespaces are narrowed by the labels they carry', async ({ page }) => {
	await seed(page, {
		'GET /management/v1/tables': { tables: ['acme$raw$a', 'acme$gold$c'] },
	});
	await seedLabels(page);
	await page.goto('/projects/acme/namespaces');
	const row = (name: string) => page.getByRole('cell').getByRole('link', { name, exact: true });
	await expect(row('raw')).toBeVisible();
	await page.getByRole('button', { name: 'Filter', exact: true }).click();
	const labels = page
		.getByRole('dialog', { name: 'Filter' })
		.getByRole('group', { name: 'Label' })
		.getByRole('checkbox');
	await expect(labels).toHaveCount(2);
	await labels.and(page.getByRole('checkbox', { name: 'owner' })).click();
	await expect(page).toHaveURL(/[?&]label=owner(&|$)/);
	await expect(row('raw')).toHaveCount(0);
	await expect(row('gold')).toBeVisible();
});

test('the list of tables leads to the dropped ones, and says so only where there are any', async ({
	page,
}) => {
	const objects = [
		{
			kind: 'table',
			id: 'acme$gold$older',
			uuid: '0b1f9c2e-0000-4000-8000-000000000003',
			location: 's3://acme/older',
			dropped_by: 'user:alice',
			dropped_at: '2023-11-11T19:31:00Z',
			expires_at: '2099-01-05T14:12:00Z',
			expired: false,
		},
	];
	await page.goto('/projects/acme/tables');
	await expect(page.getByTestId('list-count')).toHaveText('4 tables');
	await page.waitForLoadState('networkidle');
	const link = page.getByRole('link', { name: 'Dropped tables' });
	await expect(link).toHaveCount(0);

	await seed(page, {
		'GET /management/v1/warehouses/acme': warehouse('acme'),
		'GET /management/v1/warehouses/acme/trash': { objects },
	});
	await page.reload();
	await link.click();
	await expect(page.getByRole('cell', { name: /older/ }).first()).toBeVisible();
});

test('the table detail opens on its overview, and the Access tab hosts the FGA view', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/acme%24gold%24catalog');
	await expect(page.getByRole('tab', { name: 'overview' })).toHaveAttribute(
		'aria-selected',
		'true',
	);
	await page.getByRole('tab', { name: 'access' }).click();
	await expect(page.getByTestId('access-grants')).toBeVisible();
	// The schema is on the Overview tab.
	await expect(page.getByRole('heading', { name: 'Schema' })).toHaveCount(0);
});
