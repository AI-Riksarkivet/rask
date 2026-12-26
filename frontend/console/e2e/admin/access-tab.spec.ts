import { expect, test, type Page } from '@playwright/test';
import { ME_ADMIN, mockMe, signIn, takeRights, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { accessGraph, expectPerson, giveAccess, peopleOn } from '../access-page';
import { pasteSubject } from '../principal-field';
import { tableStats } from '../table-figures';
import { warehouse } from '../warehouse';

// The Access page of a table and of a warehouse: who can reach it and why, what the catalog stores behind that, and the
// grants inside a warehouse.

// Each moment is printed with the browser's offset.
test.use({ timezoneId: 'UTC' });

type Body = Record<string, unknown>;

const TABLE_ID = 'acme-wh$gold$sub$t';
const TABLE = encodeURIComponent(TABLE_ID);
const SUB = encodeURIComponent('acme-wh$gold$sub');
const GOLD = encodeURIComponent('acme-wh$gold');
const ROLE = '6f1c2b8e-1d2a-4c3b-9e8f-0a1b2c3d4e5f';
const ROLE_SUBJECT = `role:${ROLE}#assignee`;

const ALICE = 'user:dex~alice';
const CAROL = 'user:dex~carol';
const DANA = 'user:dex~dana';
const WENDY = 'user:dex~wendy';
const MAINTENANCE_KEY = 'kubernetes~system:serviceaccount:default:rask-sa-maintenance';
/** The same as the store holds it, with the `:` of a key percent-encoded. */
const MAINTENANCE = `user:${encodeURIComponent(MAINTENANCE_KEY)}`;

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

/** The reads of a table's page. Without `describe` it shows nothing. */
const DETAIL_ROUTES = {
	[`POST /v1/table/${TABLE}/describe`]: {
		version: 1,
		location: `s3://acme-bucket/${TABLE_ID}`,
		schema: { fields: [{ name: 'id', type: { type: 'int64' }, nullable: false }] },
	},
	[`POST /v1/table/${TABLE}/stats`]: tableStats(1),
	[`POST /v1/table/${TABLE}/tags/list`]: { tags: {} },
	[`POST /v1/table/${TABLE}/branches/list`]: { branches: {} },
	[`POST /v1/table/${TABLE}/index/list`]: { indexes: [] },
	[`POST /management/v1/table/${TABLE}/policy/describe`]: {
		kind: 'table',
		id: TABLE_ID,
		set: false,
	},
};

const WAREHOUSE = warehouse('acme-wh', {
	bucket: 'acme-bucket',
	created_at: '2026-12-01T00:00:00Z',
});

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
	await takeRights(page, token, { deny: ['namespace acme-wh$gold can_review_access'] });
	await seed(page, {
		...DETAIL_ROUTES,
		'GET /management/v1/warehouses/acme-wh': WAREHOUSE,
		// As the catalog answers it: with the people of each role, and with what the containers above the table give.
		[`POST /management/v1/table/${TABLE}/access/list`]: {
			object: TABLE_OBJ,
			name: TABLE_ID,
			grants: [
				{ relation: 'can_get_metadata', users: [ALICE, CAROL, DANA] },
				{ relation: 'can_read_data', users: [ALICE, CAROL, DANA] },
				{ relation: 'can_write_data', users: [ALICE, CAROL] },
				{ relation: 'can_drop', users: [ALICE, CAROL] },
				{ relation: 'can_maintain', users: [ALICE, CAROL, MAINTENANCE] },
				{ relation: 'can_grant_reader', users: [ALICE, CAROL, WENDY] },
				{ relation: 'can_refresh', users: [] },
			],
		},

		'POST /management/v1/warehouse/acme-wh/access/graph': {
			object: 'warehouse:acme-wh',
			nodes: [
				{ id: 'warehouse:acme-wh', type: 'warehouse', label: 'acme-wh' },
				{ id: WENDY, type: 'user', label: 'dex~wendy' },
				{ id: 'project:acme', type: 'project', label: 'acme' },
			],
			edges: [
				{ source: WENDY, target: 'warehouse:acme-wh', relation: 'manage_grants' },
				{ source: MAINTENANCE, target: 'warehouse:acme-wh', relation: 'maintenance' },
				// Not a grant: it links the warehouse to a namespace inside it.
				{ source: 'namespace:5e1f0c2a', target: 'warehouse:acme-wh', relation: 'child' },
				{ source: 'warehouse:acme-wh', target: 'project:acme', relation: 'project' },
			],
		},
		'POST /management/v1/warehouse/acme-wh/managed-access/describe': {
			object: 'warehouse:acme-wh',
			managed_access: false,
		},
		[`POST /management/v1/namespace/${SUB}/managed-access/describe`]: {
			object: SUB_OBJ,
			managed_access: false,
		},
		'POST /management/v1/projects/acme/access/graph': {
			object: 'project:acme',
			nodes: [
				{ id: 'project:acme', type: 'project', label: 'acme' },
				{ id: ROLE_SUBJECT, type: 'role', label: `${ROLE}#assignee` },
			],
			edges: [
				{ source: ROLE_SUBJECT, target: 'project:acme', relation: 'admin' },
				{ source: 'revision:7', target: 'project:acme', relation: 'admin_revision' },
			],
		},
		'POST /management/v1/warehouse/acme-wh/access/list': {
			object: 'warehouse:acme-wh',
			grants: [
				{ relation: 'can_get_metadata', users: [CAROL], also_held_beneath: true },
				{ relation: 'can_grant_reader', users: [WENDY] },
			],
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
			assignees: [{ user: CAROL, since: '2026-12-02T10:15:00Z' }],
		},
		[`POST /management/v1/table/${TABLE}/access/graph`]: {
			object: TABLE_OBJ,
			name: TABLE_ID,
			nodes: [
				{ id: TABLE_OBJ, type: 'table', label: TABLE_OBJ.slice(6) },
				{ id: ALICE, type: 'user', label: 'dex~alice' },
				{ id: ROLE_SUBJECT, type: 'role', label: `${ROLE}#assignee` },
				{ id: SUB_OBJ, type: 'namespace', label: SUB_OBJ.slice(10) },
			],
			edges: [
				{
					source: ALICE,
					target: TABLE_OBJ,
					relation: 'owner',
					since: '2023-12-03T10:15:00Z',
				},
				{ source: ROLE_SUBJECT, target: TABLE_OBJ, relation: 'reader' },
				{ source: TABLE_OBJ, target: SUB_OBJ, relation: 'parent' },
			],
		},
		[`POST /management/v1/namespace/${SUB}/access/graph`]: {
			object: SUB_OBJ,
			name: 'acme-wh$gold$sub',
			nodes: [
				{ id: SUB_OBJ, type: 'namespace', label: SUB_OBJ.slice(10) },
				{ id: DANA, type: 'user', label: 'dex~dana' },
				{ id: GOLD_OBJ, type: 'namespace', label: GOLD_OBJ.slice(10) },
			],
			edges: [
				{
					source: DANA,
					target: SUB_OBJ,
					relation: 'reader',
					expires_at: '2099-01-02T03:04:05Z',
				},
				{ source: SUB_OBJ, target: GOLD_OBJ, relation: 'parent' },
			],
		},
	});
});

test('a table lists who can do what and through what, and an open row says why and draws the path', async ({
	page,
}) => {
	await page.goto(`/projects/acme/tables/${TABLE}?tab=access`);
	const people = peopleOn(page, 'table');
	await expect(people.getByRole('columnheader')).toHaveText([
		'Person',
		'See',
		'Read',
		'Write',
		'Manage',
		'Maintain',
		'Give access',
		'Through',
		'Why',
	]);
	await expect(people.locator('tr[data-key]')).toHaveCount(5);
	const everything = ['See', 'Read', 'Write', 'Manage', 'Maintain', 'Give access'] as const;
	await expectPerson(people, 'dex~alice', { can: everything, through: 'Owner of this table' });
	// Carol is only in a role, which holds two grants.
	await expectPerson(people, 'dex~carol', {
		can: everything,
		through: 'Role stewards, admin of project acme +1',
	});
	await expectPerson(people, 'dex~dana', {
		can: ['See', 'Read'],
		through: 'Reader of namespace sub',
	});
	await expectPerson(people, 'dex~wendy', {
		can: ['Give access'],
		through: 'Grant manager of warehouse acme-wh',
	});
	await expectPerson(people, MAINTENANCE_KEY, {
		name: 'rask-sa-maintenance service account',
		can: ['Maintain'],
		through: 'Maintenance account of warehouse acme-wh',
	});
	// The grants of one namespace above are not the reader's to see, so the catalog is not asked for them.
	await expect(page.getByTestId('access-grants')).toContainText(
		'Not visible to you: the grants on namespace acme-wh › gold. So a reason above may be missing.',
	);
	expect(await calls(page, `/management/v1/namespace/${GOLD}/access/graph`)).toEqual([]);

	const why = page.getByTestId('access-why');
	await people.getByRole('button', { name: 'Why dex~dana can reach this table' }).focus();
	await page.keyboard.press('Enter');
	await expect(why).toContainText(
		'dex~dana can see and read this table because they are a reader of namespace gold › sub, and everything in it inherits that.',
	);
	await expect(why).toContainText('Until 2 Jan 2099, 03:04');
	await expect(why.getByTestId('access-path').getByRole('listitem')).toHaveText([
		'Person dex~dana',
		'reader Namespace sub',
		'holds Table t',
	]);
	await expect(why.getByRole('link', { name: 'Access of namespace sub' })).toHaveAttribute(
		'href',
		`/projects/acme/namespaces/${SUB}?tab=access`,
	);

	// Another row closes the one that is open.
	await people.locator('tr[data-key="dex~carol"]').click();
	await expect(why).toHaveCount(1);
	await expect(why).toContainText(
		'dex~carol can do everything on this table because they are in the role stewards, which is an admin of project acme, and everything in it inherits that.',
	);
	await expect(why).toContainText(
		'They are also in the role stewards, which is a reader of this table. That adds nothing to it.',
	);
	await expect(why.getByTestId('access-path').getByRole('listitem')).toHaveText([
		'Person dex~carol',
		'is in Role stewards',
		'admin Project acme',
		'holds Warehouse acme-wh',
		'holds Namespace gold',
		'holds Namespace sub',
		'holds Table t',
	]);
});

test('a grant to a role that shows on nobody’s row is listed below them, and can be taken back', async ({
	page,
}) => {
	const EMPTY = '0b1c2d3e-4f5a-4b6c-8d7e-8f9a0b1c2d3e';
	const HIDDEN = '1c2d3e4f-5a6b-4c7d-8e8f-9a0b1c2d3e4f';
	const doors = `POST /management/v1/table/${TABLE}/access`;
	await seed(page, {
		[`${doors}/graph`]: accessGraph(TABLE_OBJ, [
			{ source: ALICE, target: TABLE_OBJ, relation: 'owner' },
			{ source: `role:${EMPTY}#assignee`, target: TABLE_OBJ, relation: 'writer' },
			{ source: `role:${HIDDEN}#assignee`, target: TABLE_OBJ, relation: 'reader' },
		]),
		[`${doors}/revoke`]: {
			object: TABLE_OBJ,
			user: `role:${EMPTY}#assignee`,
			relation: 'writer',
			granted: false,
			changed: true,
		},
		[`GET /management/v1/projects/acme/roles/${EMPTY}`]: {
			...ROLE_ROW,
			id: EMPTY,
			name: 'night-shift',
			assignees: [],
		},
	});
	await page.goto(`/projects/acme/tables/${TABLE}?tab=access`);
	const access = page.getByTestId('access-grants');
	await expect(access).toContainText(
		'The role 1c2d3e4f is a reader of this table. Who is in it is not visible to you.',
	);
	await expect(access).toContainText(
		'The role night-shift is a writer of this table, and nobody is in it.',
	);
	await access.getByRole('button', { name: 'Take back from role night-shift' }).click();
	const question = page.getByRole('alertdialog', {
		name: 'Take back writer on table acme-wh › gold › sub › t from the role night-shift?',
	});
	await expect(question).toContainText('Nobody is in the role, so nobody loses anything.');
	await question.getByRole('button', { name: 'Take back' }).click();
	await expect(page.getByTestId('access-outcome')).toHaveText(
		'The role night-shift is no longer a writer of this table.',
	);
	expect(
		(await calls(page, `/management/v1/table/${TABLE}/access/revoke`)).map((c) => c.body),
	).toEqual([{ user: `role:${EMPTY}#assignee`, relation: 'writer' }]);
});

test('the grants as they are stored and the catalog’s own action names stand behind a fold', async ({
	page,
}) => {
	await page.goto(`/projects/acme/tables/${TABLE}?tab=access`);
	const fold = page.getByRole('button', { name: /^As the catalog stores it/ });
	await expect(fold).toHaveAttribute('aria-expanded', 'false');
	await expect(page.getByTestId('access-grants')).not.toContainText('can_read_data');
	await fold.click();

	const held = page.getByTestId('grants-held');
	const heldBy = (who: string) => held.getByRole('row').filter({ hasText: who });
	await expect(held.getByRole('columnheader')).toHaveText([
		'Who',
		'Access level',
		'Held on',
		'Since',
		'Take back',
	]);
	await expect(heldBy('dex~alice')).toContainText('owner');
	await expect(heldBy('dex~alice')).toContainText('this table');
	await expect(
		heldBy('dex~alice').getByRole('cell', { name: '3 Dec 2023', exact: true }).locator('time'),
	).toHaveAttribute('title', '2023-12-03 10:15:00 UTC');
	// The catalog gave no time for this one.
	await expect(heldBy('dex~wendy').locator('time')).toHaveCount(0);
	await expect(heldBy('role stewards').filter({ hasText: 'this table' })).toContainText('reader');
	// Dana's grant is on the namespace, so it must not be listed for the table as well.
	await expect(heldBy('dex~dana')).toHaveCount(1);
	await expect(heldBy('dex~dana')).not.toContainText('this table');
	await expect(heldBy('dex~dana')).toContainText('until 2 Jan 2099, 03:04');
	await expect(heldBy('dex~dana').getByRole('link')).toHaveText('namespace acme-wh › gold › sub');
	await expect(heldBy('dex~dana').getByRole('link')).toHaveAttribute(
		'href',
		`/projects/acme/namespaces/${SUB}?tab=access`,
	);
	await expect(heldBy('dex~wendy')).toContainText('manage_grants');
	await expect(
		heldBy('dex~wendy').getByRole('link', { name: 'warehouse acme-wh' }),
	).toHaveAttribute('href', '/projects/acme/warehouses/acme-wh?tab=access');
	await expect(heldBy('role stewards').getByRole('link', { name: 'project acme' })).toHaveAttribute(
		'href',
		'/projects/acme/access',
	);
	await expect(
		heldBy('rask-sa-maintenance').getByRole('button', { name: `Copy ${MAINTENANCE_KEY}` }),
	).toBeVisible();
	// These tuples are not grants.
	for (const structural of ['parent', 'child', 'admin_revision', 'namespace:5e1f0c2a']) {
		await expect(held.getByRole('row').filter({ hasText: structural })).toHaveCount(0);
	}

	const effective = page.getByTestId('grants-effective');
	await expect(effective.getByRole('row').filter({ hasText: 'can_read_data' })).toContainText(
		'dex~dana',
	);
	// Nobody may do this.
	await expect(effective.getByRole('row').filter({ hasText: 'can_refresh' })).toHaveCount(0);
	expect(await calls(page, `/management/v1/namespace/${SUB}/access/list`)).toHaveLength(0);
});

test('a warehouse lists the grants on what is in it, and one on a dropped table can be taken back there', async ({
	page,
}) => {
	const uuid = '9c8b7a6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d';
	const dropped = {
		kind: 'table',
		object: `table:${uuid}`,
		name: 'acme-wh$gold$old',
		user: 'user:dex~erin',
		relation: 'writer',
		trashed: { uuid, expires_at: '2099-02-03T04:05:06+00:00' },
		expires_at: null,
	};
	// Its time to be restored has passed, and its grants are not yet removed.
	const lapsed = {
		...dropped,
		object: 'table:a1b2c3d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d',
		name: 'acme-wh$gold$older',
		user: 'user:dex~frank',
		trashed: {
			uuid: 'a1b2c3d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d',
			expires_at: '2020-02-03T04:05:06+00:00',
		},
	};
	// The warehouse's own grant, which is among the grants held.
	const own = {
		kind: 'warehouse',
		object: 'warehouse:acme-wh',
		name: 'acme-wh',
		user: 'user:dex~wendy',
		relation: 'manage_grants',
		trashed: null,
		expires_at: null,
	};
	// The door orders the grants by object, and its page token is the last object read.
	const door = '/management/v1/warehouses/acme-wh/grants?limit=100';
	const nextPage = `GET ${door}&page_token=${encodeURIComponent(TABLE_OBJ)}`;
	const revoke = `/management/v1/table/${encodeURIComponent('acme-wh$gold$old')}/access/revoke`;
	await seed(page, {
		[`GET ${door}`]: {
			grants: [
				{
					kind: 'table',
					object: TABLE_OBJ,
					name: TABLE_ID,
					user: 'user:dex~alice',
					relation: 'reader',
					expires_at: '2020-01-02T03:04:05Z',
					since: '2020-01-01T00:00:00Z',
					trashed: null,
				},
			],
			page_token: TABLE_OBJ,
		},
		[nextPage]: { grants: [dropped, lapsed, own], page_token: null },
		[`POST ${revoke.replace('old', 'older')}?uuid=${lapsed.trashed.uuid}`]: {
			status: 403,
			body: {
				type: 'https://lance.org/problems/permissiondeniederror',
				title: 'PermissionDeniedError',
				status: 403,
				code: 15,
				detail: 'forbidden',
				error: 'forbidden',
			},
		},
		[`POST ${revoke}?uuid=${uuid}`]: {
			object: `table:${uuid}`,
			name: 'acme-wh$gold$old',
			user: 'user:dex~erin',
			relation: 'writer',
			granted: false,
			changed: true,
		},
	});
	await page.goto('/projects/acme/warehouses/acme-wh?tab=access');
	const access = page.getByTestId('access-grants');
	await expect(access).toContainText(
		'Whoever has access to something in this warehouse sees the warehouse too, and is not in this list.',
	);
	await access.getByRole('button', { name: 'Access to what is in it' }).click();
	const within = page.getByTestId('grants-within');
	const rowOf = (who: string) => within.getByRole('row').filter({ hasText: who });
	await expect(rowOf('dex~alice')).toContainText('ended 2 Jan 2020, 03:04');
	await expect(rowOf('dex~alice').getByRole('link')).toHaveText('table acme-wh › gold › sub › t');
	await expect(
		rowOf('dex~alice').getByRole('cell', { name: '1 Jan 2020', exact: true }),
	).toBeVisible();
	await within.getByRole('button', { name: 'Show more grants' }).click();
	await expect(rowOf('dex~erin')).toContainText('Dropped can be restored until 3 Feb 2099, 04:05');
	await expect(rowOf('dex~wendy')).toHaveCount(0);
	await expect(within).toContainText(
		'restoring it brings back all but the ones you take back here',
	);
	await expect(rowOf('dex~frank')).toContainText('could be restored until 3 Feb 2020, 04:05');
	const confirm = (name: string) =>
		page.getByRole('alertdialog', { name }).getByRole('button', { name: 'Take back' }).click();
	await rowOf('dex~frank')
		.getByRole('button', { name: /^Take back/ })
		.click();
	await expect(page.getByRole('alertdialog')).toContainText(
		'loses this grant for good: restoring the table does not bring it back.',
	);
	await confirm('Take back writer on dropped table acme-wh › gold › older?');
	await expect(within.getByRole('alert')).toContainText(
		'was not taken back: you may not take back access on it, or it is no longer there.',
	);
	await seed(page, { [nextPage]: { grants: [lapsed, own], page_token: null } });
	await rowOf('dex~erin')
		.getByRole('button', {
			name: 'Take back writer on dropped table acme-wh › gold › old from dex~erin',
		})
		.click();
	await confirm('Take back writer on dropped table acme-wh › gold › old?');
	await expect(rowOf('dex~erin')).toHaveCount(0);
	expect((await calls(page, `${revoke}?uuid=${uuid}`))[0]?.body).toEqual({
		user: 'dex~erin',
		relation: 'writer',
	});
});

test('the dialog offers the project’s roles and people, says what a level adds, and says why a list is missing', async ({
	page,
}) => {
	const give = page.getByRole('button', { name: 'Give access', exact: true });
	const dialog = page.getByRole('dialog');
	await page.goto(`/projects/acme/tables/${TABLE}?tab=access`);
	await give.click();
	const field = dialog.getByRole('combobox', { name: 'Person or role' });
	await field.click();
	await expect(page.getByRole('option')).toHaveText(['role stewards', 'dex~bob member, admin']);
	// The typed text is offered too, so that somebody outside the project can be entered.
	await page.getByLabel('Person or role: search').fill('stew');
	await expect(page.getByRole('option')).toHaveText(['role stewards', 'Use stew']);
	await page.getByRole('option', { name: 'role stewards' }).click();
	await expect(field).toHaveText('role stewards');
	await dialog.getByRole('radio', { name: /^Writer/ }).check();
	await expect(dialog).toContainText(
		'Everyone in the role stewards will be able to see, read and write this table.',
	);
	await pasteSubject(page, dialog, 'Person or role', 'dex~dana');
	await expect(dialog).toContainText(
		'dex~dana can already see and read it, as reader of namespace sub. With this they can also write it.',
	);
	// A name that is no key names nobody, and the catalog would refuse it.
	await pasteSubject(page, dialog, 'Person or role', 'dana');
	await expect(dialog).toContainText('The catalog knows nobody as “dana”.');
	await expect(dialog.getByRole('button', { name: 'Give access' })).toBeDisabled();

	// Everybody else in the role would get the level too, and the catalog refuses it all the same.
	await seed(page, {
		[`GET /management/v1/projects/acme/roles/${ROLE}`]: {
			...ROLE_ROW,
			assignees: [{ user: `user:${ME_ADMIN.sub}`, since: '2026-12-02T10:15:00Z' }],
		},
		[`POST /management/v1/table/${TABLE}/access/grant`]: { status: 403, body: { detail: 'no' } },
	});
	await page.reload();
	await giveAccess(page, { who: ROLE_SUBJECT, shown: 'role stewards', level: 'Writer' });
	await expect(dialog.getByRole('alert')).toHaveText(
		'Writer was not given: you are in the role, and nobody may raise their own access.',
	);

	await takeRights(page, token, {
		deny: ['project acme can_read_assignments', 'project acme can_list_roles'],
	});
	await page.goto('/projects/acme/warehouses/acme-wh?tab=access');
	await give.click();
	await expect(dialog).toContainText(
		'Project acme does not list its members: not visible to you; its roles: not visible to you. Paste an id for anyone else.',
	);
});
