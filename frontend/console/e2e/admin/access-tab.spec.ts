import { expect, test, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';

// An object's Access, open as the tab renders: every grant at the level it is held (the object's own
// listing and each container's), a level the catalog refuses as one line naming it, and why a person or
// role the reader picks from the project may act, with the graph read one hop at a time. The doors are
// seeded on the mock catalog with the shapes the catalog answers (`access.py`, `members.py`,
// `roles.py`) and asserted through its per-bearer ledger.

type Body = Record<string, unknown>;

const TABLE_ID = 'acme-wh$gold$sub$t';
const TABLE = encodeURIComponent(TABLE_ID);
const SUB = encodeURIComponent('acme-wh$gold$sub');
const GOLD = encodeURIComponent('acme-wh$gold');
const ROLE = '6f1c2b8e-1d2a-4c3b-9e8f-0a1b2c3d4e5f';
const ROLE_SUBJECT = `role:${ROLE}#assignee`;

const TABLE_OBJ = 'table:0d4a7c1e-5b6f-4a2e-8c9d-1e2f3a4b5c6d';
const SUB_OBJ = 'namespace:3b2a1c0d-9e8f-4a7b-8c6d-5e4f3a2b1c0d';
const GOLD_OBJ = 'namespace:7a6b5c4d-3e2f-4a1b-9c0d-8e7f6a5b4c3d';

const ROLE_ROW = {
	id: ROLE,
	project: 'acme',
	name: 'stewards',
	created_at: '2026-12-01T00:00:00Z',
	created_by: 'user:dex~e2e',
	managed_by: 'self',
};

/** The table-detail aggregate's upstream parts: the page is gated on `describe`. */
const DETAIL_ROUTES = {
	[`POST /v1/table/${TABLE}/describe`]: {
		version: 1,
		location: `s3://acme-bucket/${TABLE_ID}`,
		schema: { fields: [{ name: 'id', type: 'int64', nullable: false }] },
	},
	[`POST /v1/table/${TABLE}/stats`]: { num_rows: 1, total_bytes: 10, num_indices: 0 },
	[`POST /v1/table/${TABLE}/version/list`]: {
		versions: [{ version: 1, timestamp_millis: 1_700_000_000_000, manifest_size: 512 }],
	},
	[`POST /v1/table/${TABLE}/tags/list`]: { tags: {} },
	[`POST /v1/table/${TABLE}/branches/list`]: { branches: {} },
	[`POST /v1/table/${TABLE}/index/list`]: { indexes: [] },
	[`POST /management/v1/table/${TABLE}/policy/describe`]: {
		kind: 'table',
		id: TABLE_ID,
		set: false,
	},
};

const WAREHOUSE = {
	id: 'acme-wh',
	project: 'acme',
	bucket: 'acme-bucket',
	root_uri: 's3://acme-bucket',
	created_at: '2026-12-01T00:00:00Z',
	status: 'active',
};

let token: string;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

const calls = async (page: Page, path: string): Promise<Body[]> => {
	const res = await page.request.get(`${MOCK_CATALOG}/__mock/calls`, {
		headers: { authorization: `Bearer ${token}` },
	});
	return ((await res.json()) as { calls: Body[] }).calls.filter((c) => c.path === path);
};

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await seed(page, {
		...DETAIL_ROUTES,
		'GET /management/v1/warehouses/acme-wh': WAREHOUSE,
		[`POST /management/v1/table/${TABLE}/access/list`]: {
			object: TABLE_OBJ,
			name: TABLE_ID,
			grants: [
				{ relation: 'can_read_data', users: ['user:dex~alice'] },
				{ relation: 'can_write_data', users: [] },
			],
		},
		[`POST /management/v1/namespace/${SUB}/access/list`]: {
			object: SUB_OBJ,
			grants: [{ relation: 'can_get_metadata', users: ['user:dex~dana'] }],
		},
		[`POST /management/v1/namespace/${GOLD}/access/list`]: {
			status: 403,
			body: { detail: 'forbidden' },
		},
		'POST /management/v1/warehouse/acme-wh/access/list': {
			object: 'warehouse:acme-wh',
			grants: [{ relation: 'can_read_assignments', users: ['user:dex~wendy'] }],
		},
		'POST /management/v1/projects/acme/access/list': {
			object: 'project:acme',
			grants: [{ relation: 'can_read_assignments', users: [ROLE_SUBJECT] }],
		},
		'GET /management/v1/projects/acme/members': {
			members: [
				{ user: 'user:dex~bob', relation: 'member', managed_by: 'self' },
				{ user: 'user:dex~bob', relation: 'admin', managed_by: 'git' },
			],
		},
		'GET /management/v1/projects/acme/roles': { roles: [ROLE_ROW] },
		[`GET /management/v1/projects/acme/roles/${ROLE}`]: {
			...ROLE_ROW,
			assignees: ['user:dex~carol'],
		},
		[`POST /management/v1/table/${TABLE}/access/check`]: {
			object: TABLE_OBJ,
			name: TABLE_ID,
			user: ROLE_SUBJECT,
			relation: 'can_read_data',
			allowed: true,
		},
		[`POST /management/v1/table/${TABLE}/access/graph`]: {
			object: TABLE_OBJ,
			name: TABLE_ID,
			nodes: [
				{ id: TABLE_OBJ, type: 'table', label: TABLE_OBJ.slice(6) },
				{ id: ROLE_SUBJECT, type: 'role', label: `${ROLE}#assignee` },
				{ id: SUB_OBJ, type: 'namespace', label: SUB_OBJ.slice(10) },
			],
			edges: [
				{ source: ROLE_SUBJECT, target: TABLE_OBJ, relation: 'reader' },
				{ source: TABLE_OBJ, target: SUB_OBJ, relation: 'parent' },
			],
		},
		[`POST /management/v1/namespace/${SUB}/access/graph`]: {
			object: SUB_OBJ,
			name: 'acme-wh$gold$sub',
			nodes: [
				{ id: SUB_OBJ, type: 'namespace', label: SUB_OBJ.slice(10) },
				{ id: GOLD_OBJ, type: 'namespace', label: GOLD_OBJ.slice(10) },
			],
			edges: [{ source: SUB_OBJ, target: GOLD_OBJ, relation: 'parent' }],
		},
	});
});

test('the Access tab lists every grant at the level it is held, and a refused level in words', async ({
	page,
}) => {
	await page.goto(`/catalog/tables/${TABLE}?tab=access`);
	const grants = page.getByTestId('access-grants');
	// Open as the tab renders: nothing to click before the grants show.
	const row = (relation: string) => grants.getByRole('row').filter({ hasText: relation });
	await expect(row('can_read_data')).toContainText('user:dex~alice');
	await expect(row('can_read_data')).toContainText('this table');
	await expect(row('can_get_metadata')).toContainText('user:dex~dana');
	await expect(row('can_get_metadata').getByRole('link')).toHaveText(
		'namespace acme-wh › gold › sub',
	);
	await expect(row('can_get_metadata').getByRole('link')).toHaveAttribute(
		'href',
		`/catalog/namespaces/${SUB}`,
	);
	await expect(row('can_read_assignments').first()).toContainText('user:dex~wendy');
	await expect(grants.getByRole('link', { name: 'warehouse acme-wh' })).toHaveAttribute(
		'href',
		'/catalog/warehouses/acme-wh',
	);
	// The project's level, read from the project the warehouse's record names.
	await expect(grants.getByRole('link', { name: 'project acme' })).toHaveAttribute(
		'href',
		'/projects/acme',
	);
	// The relation nobody holds is not a row.
	await expect(row('can_write_data')).toHaveCount(0);
	await expect(grants).toContainText(
		'Grants held on namespace acme-wh › gold: not visible to you.',
	);
});

test('why: a role picked from the project is checked, and the graph opens one hop at a time', async ({
	page,
}) => {
	await page.goto(`/catalog/tables/${TABLE}?tab=access`);
	const grants = page.getByTestId('access-grants');
	await grants.getByLabel('Check for').click();
	// The project's roles and members as the catalog names them, one choice per subject, then paste.
	await expect(page.getByRole('option')).toHaveText([
		'role stewards',
		'user:dex~bob · member, admin',
		'Paste an id…',
	]);
	await page.getByRole('option', { name: 'role stewards' }).click();
	await grants.getByLabel('Action to check').click();
	await page.getByRole('option', { name: 'can_read_data' }).click();
	await grants.getByRole('button', { name: 'Check', exact: true }).click();
	await expect(grants.getByTestId('access-verdict')).toContainText(
		`${ROLE_SUBJECT} can can_read_data on this table.`,
	);
	expect((await calls(page, `/management/v1/table/${TABLE}/access/check`))[0]?.body).toEqual({
		user: ROLE_SUBJECT,
		relation: 'can_read_data',
	});

	const graph = grants.getByTestId('access-graph');
	await expect(graph).toContainText('role stewards');
	await expect(graph).toContainText('acme-wh › gold › sub › t');
	// The container is named by its path before its own grants are read.
	await expect(graph).toContainText('acme-wh › gold › sub');
	expect(await calls(page, `/management/v1/namespace/${SUB}/access/graph`)).toHaveLength(0);

	await graph
		.getByRole('button', { name: 'Show the grants on namespace acme-wh › gold › sub' })
		.click();
	await expect(graph).toContainText('acme-wh › gold');
	expect(await calls(page, `/management/v1/namespace/${SUB}/access/graph`)).toHaveLength(1);

	await graph.getByRole('button', { name: 'Show who holds role stewards' }).click();
	await expect(graph).toContainText('dex~carol');
});

test('a warehouse checks at its own door, and a refused people read leaves paste with why', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/projects/acme/members': { status: 403, body: { detail: 'forbidden' } },
		'GET /management/v1/projects/acme/roles': { status: 403, body: { detail: 'forbidden' } },
		'POST /management/v1/warehouse/acme-wh/access/check': {
			object: 'warehouse:acme-wh',
			user: 'user:dex~svc',
			relation: 'can_read_assignments',
			allowed: false,
		},
		'POST /management/v1/warehouse/acme-wh/access/graph': {
			object: 'warehouse:acme-wh',
			nodes: [
				{ id: 'warehouse:acme-wh', type: 'warehouse', label: 'acme-wh' },
				{ id: 'project:acme', type: 'project', label: 'acme' },
			],
			edges: [{ source: 'warehouse:acme-wh', target: 'project:acme', relation: 'project' }],
		},
	});
	await page.goto('/catalog/warehouses/acme-wh');
	const grants = page.getByTestId('access-grants');
	await expect(grants.getByRole('row').filter({ hasText: 'this warehouse' })).toContainText(
		'user:dex~wendy',
	);
	await expect(grants).toContainText(
		'Project acme does not list its members: not visible to you; its roles: not visible to you. Paste an id for anyone else.',
	);
	await grants.getByLabel('Check for: principal id').fill('dex~svc');
	await grants.getByLabel('Action to check').click();
	await page.getByRole('option', { name: 'can_read_assignments' }).click();
	await grants.getByRole('button', { name: 'Check', exact: true }).click();
	await expect(grants.getByTestId('access-verdict')).toContainText(
		'user:dex~svc cannot can_read_assignments on this warehouse.',
	);
	expect((await calls(page, '/management/v1/warehouse/acme-wh/access/check'))[0]?.body).toEqual({
		user: 'dex~svc',
		relation: 'can_read_assignments',
	});
	await expect(grants.getByTestId('access-graph')).toContainText('acme');
});
