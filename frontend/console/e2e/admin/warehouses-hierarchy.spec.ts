import { test, expect, type Page, type Route } from '@playwright/test';
import { signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { cellUnder } from '../table-cell';
import { accessGraph, expectPerson, giveAccess, peopleOn, takeBack } from '../access-page';

// The way from a warehouse to its namespaces and tables and back up, and the warehouse's trash.

const json = (route: Route, body: unknown, status = 200) =>
	route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

const ME_ALICE = {
	sub: 'user:alice',
	name: 'Alice',
	email: 'alice@example.com',
	estate_admin: true,
	can_create_project: true,
	projects: [{ project: 'acme', role: 'admin' }],
};

const PROJECTS = [
	{
		project: 'acme',
		warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
		admins: ['alice'],
	},
];

const WAREHOUSE = {
	id: 'acme-wh',
	project: 'acme',
	bucket: 'acme-bucket',
	root_uri: 's3://acme-bucket',
	created_at: '2026-07-01T00:00:00Z',
	status: 'active',
};

// `silver` holds one table of its own and one in the namespace beneath it.
const TABLES = [
	'acme-wh$silver$features',
	'acme-wh$silver$deep$vectors',
	'acme-wh$gold$catalog',
	'other-wh$bronze$events',
];

let token: string;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await page.route('**/api/catalog/management/v1/me', (route) => json(route, ME_ALICE));
	await seed(page, {
		'GET /management/v1/projects': { projects: PROJECTS },
		'GET /management/v1/warehouses/acme-wh': { status: 200, body: WAREHOUSE },
		// `raw` has no tables.
		'GET /v1/namespace/acme-wh/list': { namespaces: ['silver', 'gold', 'raw'] },
		'GET /v1/namespace/acme-wh%24silver/list': { namespaces: ['deep'] },
		'GET /management/v1/tables': { tables: TABLES },
	});
});

const postsTo = async (page: Page, path: string): Promise<unknown[]> => {
	const res = await page.request.get(`${MOCK_CATALOG}/__mock/calls`, {
		headers: { authorization: `Bearer ${token}` },
	});
	const { calls } = (await res.json()) as {
		calls: { method: string; path: string; body: unknown }[];
	};
	return calls.filter((c) => c.method === 'POST' && c.path === path).map((c) => c.body);
};

test('a level on a warehouse that lets its holder do nothing with the data is listed, given and taken back', async ({
	page,
}) => {
	const ACCESS = '/management/v1/warehouse/acme-wh/access';
	const MANAGER = {
		source: 'user:dex~alice',
		target: 'warehouse:acme-wh',
		relation: 'manage_grants',
	};
	const change = { object: 'warehouse:acme-wh', user: 'user:dex~svc', relation: 'decider' };
	await seed(page, {
		[`POST ${ACCESS}/list`]: {
			object: 'warehouse:acme-wh',
			grants: [
				{ relation: 'can_get_metadata', users: [] },
				{ relation: 'can_grant_decider', users: ['user:dex~alice'] },
			],
		},
		[`POST ${ACCESS}/graph`]: accessGraph('warehouse:acme-wh', [MANAGER]),
		[`POST ${ACCESS}/my-permissions`]: {
			object: 'warehouse:acme-wh',
			subject: 'user:dex~alice',
			permissions: { can_grant_decider: true, can_revoke_grant: true },
		},
		[`POST ${ACCESS}/grant`]: { ...change, granted: true, changed: true },
		[`POST ${ACCESS}/revoke`]: { ...change, granted: false, changed: true },
	});
	await page.goto('/projects/acme/warehouses/acme-wh');
	const people = peopleOn(page, 'warehouse');
	await expectPerson(people, 'dex~alice', {
		can: ['Give access'],
		through: 'Grant manager of this warehouse',
	});
	await seed(page, {
		[`POST ${ACCESS}/graph`]: accessGraph('warehouse:acme-wh', [
			MANAGER,
			{ source: 'user:dex~svc', target: 'warehouse:acme-wh', relation: 'decider' },
		]),
	});
	await giveAccess(page, { who: 'dex~svc', level: 'Decider' });
	await expectPerson(people, 'dex~svc', {
		name: 'dex~svc asks what others may do',
		can: [],
		through: 'Decider of this warehouse',
	});
	expect(await postsTo(page, `${ACCESS}/grant`)).toEqual([
		{ user: 'dex~svc', relation: 'decider' },
	]);

	await takeBack(page, people, {
		who: 'dex~svc',
		level: 'decider',
		on: 'warehouse acme-wh',
		says: 'They can no longer ask what others may do.',
	});
	await expect(page.getByTestId('access-outcome')).toHaveText(
		'dex~svc is no longer a decider of this warehouse.',
	);
	expect(await postsTo(page, `${ACCESS}/revoke`)).toEqual([
		{ user: 'dex~svc', relation: 'decider' },
	]);
});

test.describe('the warehouse trash', () => {
	// The page shows times in the browser's zone.
	test.use({ timezoneId: 'UTC' });

	const DROPPED_NAMESPACE = {
		kind: 'namespace',
		id: 'acme-wh$staging',
		uuid: '5e883388-5ab8-46ff-b835-7d29bf4a72f6',
		location: 's3://acme-bucket/staging',
		dropped_by: 'user:alice',
		dropped_at: '2026-11-20T08:00:00Z',
		expires_at: '2026-11-27T08:00:00Z',
		expired: false,
	};
	const DROPPED_TABLE = {
		kind: 'table',
		id: 'acme-wh$silver$old',
		uuid: '0b1f9c2e-0000-4000-8000-000000000002',
		location: 's3://acme-bucket/silver/old.lance',
		dropped_by: 'user:alice',
		dropped_at: '2026-11-21T09:30:00Z',
		expires_at: '2026-11-28T09:30:00Z',
		expired: false,
	};
	const TRASH = 'GET /management/v1/warehouses/acme-wh/trash';

	/** The undrops sent, with their query. */
	const undrops = async (page: Page): Promise<string[]> => {
		const res = await page.request.get(`${MOCK_CATALOG}/__mock/calls`, {
			headers: { authorization: `Bearer ${token}` },
		});
		const { calls } = (await res.json()) as { calls: { method: string; path: string }[] };
		return calls
			.filter((c) => c.method === 'POST' && c.path.includes('/undrop'))
			.map((c) => c.path);
	};

	test('lists what the warehouse dropped by path and deadline, and restores a namespace from it', async ({
		page,
	}) => {
		await seed(page, {
			[TRASH]: { objects: [DROPPED_NAMESPACE, DROPPED_TABLE] },
			[`POST /management/v1/namespace/acme-wh%24staging/undrop?uuid=${DROPPED_NAMESPACE.uuid}`]: {
				properties: {},
			},
		});
		await page.goto('/projects/acme/warehouses/acme-wh');
		const trash = page.locator('section', { has: page.getByRole('heading', { name: 'Trash' }) });
		const namespaceRow = trash.getByRole('row').filter({ hasText: 'acme-wh › staging' });
		await expect(namespaceRow).toContainText('Namespace');
		await expect(namespaceRow).toContainText('2026-11-20 08:00:00 UTC');
		await expect(namespaceRow).toContainText('2026-11-27 08:00:00 UTC');
		const tableRow = trash.getByRole('row').filter({ hasText: 'acme-wh › silver › old' });
		await expect(tableRow).toContainText('Table');
		await expect(tableRow).toContainText('2026-11-28 09:30:00 UTC');
		await expect(
			page.getByRole('cell').getByRole('link', { name: 'staging', exact: true }),
		).toHaveCount(0);

		// Read after the undrop.
		await seed(page, {
			[TRASH]: { objects: [DROPPED_TABLE] },
			'GET /v1/namespace/acme-wh/list': { namespaces: ['silver', 'gold', 'raw', 'staging'] },
		});
		await trash.getByRole('button', { name: 'Undrop acme-wh › staging' }).click();

		await expect(namespaceRow).toHaveCount(0);
		await expect(tableRow).toBeVisible();
		await expect(
			page.getByRole('cell').getByRole('link', { name: 'staging', exact: true }),
		).toBeVisible();
		expect(await undrops(page)).toEqual([
			`/management/v1/namespace/acme-wh%24staging/undrop?uuid=${DROPPED_NAMESPACE.uuid}`,
		]);
	});

	test('a refused undrop keeps the entry and shows the catalog’s detail beside that entry alone', async ({
		page,
	}) => {
		const detail = 'a table holds the name acme-wh$silver$old: restore it under another name';
		// Two drops of the same name.
		const earlier = {
			...DROPPED_TABLE,
			uuid: '0b1f9c2e-0000-4000-8000-000000000001',
			dropped_at: '2026-11-19T09:30:00Z',
		};
		await seed(page, {
			[TRASH]: { objects: [earlier, DROPPED_TABLE] },
			'POST /management/v1/table/acme-wh%24silver%24old/undrop': {
				status: 409,
				body: {
					type: 'https://lance.org/problems/tablealreadyexistserror',
					title: 'TableAlreadyExistsError',
					status: 409,
					code: 5,
					detail,
				},
			},
		});
		await page.goto('/projects/acme/warehouses/acme-wh');
		const trash = page.locator('section', { has: page.getByRole('heading', { name: 'Trash' }) });
		const rows = trash.getByRole('row').filter({ hasText: 'acme-wh › silver › old' });
		await expect(rows).toHaveCount(2);
		await rows
			.first()
			.getByRole('button', { name: /^Undrop acme-wh › silver › old/ })
			.click();

		await expect(rows.first().getByRole('alert')).toHaveText(detail);
		await expect(trash.getByRole('alert')).toHaveCount(1);
		await expect(rows).toHaveCount(2);
		expect(await undrops(page)).toEqual([
			`/management/v1/table/acme-wh%24silver%24old/undrop?uuid=${earlier.uuid}`,
		]);
	});
});

test('drills warehouse → namespace → table, and the breadcrumb leads back up', async ({ page }) => {
	await page.goto('/projects/acme/warehouses/acme-wh');

	await expect(page).toHaveURL(/\/projects\/acme\/warehouses\/acme-wh$/);
	await expect(page.getByText('s3://acme-bucket')).toBeVisible();
	const up = page.locator('#main-content').getByRole('link', { name: 'acme', exact: true });
	await expect(up).toHaveAttribute('href', '/projects/acme');
	const silverRow = page.getByRole('cell').getByRole('link', { name: 'silver', exact: true });
	await expect(silverRow).toBeVisible();
	await expect(
		page.getByRole('cell').getByRole('link', { name: 'gold', exact: true }),
	).toBeVisible();
	// Only the column's heading says that nested tables are counted.
	await expect(await cellUnder(page, 'silver', 'Tables, nested included')).toHaveText('2');
	await expect(page.getByText('nested namespaces included')).toHaveCount(0);
	await expect(await cellUnder(page, 'raw', 'Tables, nested included')).toHaveText('0');
	await expect(
		page.getByRole('cell').getByRole('link', { name: 'bronze', exact: true }),
	).toHaveCount(0);
	await silverRow.click();

	await expect(page).toHaveURL(/\/projects\/acme\/namespaces\/acme-wh%24silver$/);
	await expect(page.getByRole('link', { name: 'deep', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme/namespaces/acme-wh%24silver%24deep',
	);
	await page.getByRole('link', { name: 'features', exact: true }).click();

	await expect(page).toHaveURL(/\/projects\/acme\/tables\/acme-wh%24silver%24features$/);
	await expect(page.getByRole('heading', { level: 1 })).toHaveText('acme-wh › silver › features');
	const crumbs = page.getByRole('navigation', { name: 'Breadcrumb' });
	await expect(crumbs.getByRole('link', { name: 'silver', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme/namespaces/acme-wh%24silver',
	);
	await expect(crumbs.getByRole('link', { name: 'acme-wh', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme/warehouses/acme-wh',
	);
});
