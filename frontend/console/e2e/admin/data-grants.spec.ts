import { expect, test, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { accessGraph, expectPerson, giveAccess, peopleOn } from '../access-page';

import { pasteSubject } from '../principal-field';
import { tableStats } from '../table-stats';
import { warehouse } from '../warehouse';

// Giving access to a table and taking it back, on its Access page.

type Body = Record<string, unknown>;

const TABLE = 'db1%24t'; // `db1$t` in a URL
const TABLE_ACCESS = `/management/v1/table/${TABLE}/access`;

const DESCRIBE = {
	version: 1,
	location: 's3://lance-catalog/db1$t',
	schema: { fields: [{ name: 'id', type: { type: 'int64' }, nullable: false }] },
};

/** Without `describe` the page shows nothing. Its other reads may answer 404. */
const DETAIL_ROUTES = {
	[`POST /v1/table/${TABLE}/describe`]: DESCRIBE,
	[`POST /v1/table/${TABLE}/stats`]: tableStats(1, 10),
	[`POST /v1/table/${TABLE}/tags/list`]: { tags: {} },
	[`POST /v1/table/${TABLE}/branches/list`]: { branches: {} },
	[`POST /v1/table/${TABLE}/index/list`]: { indexes: [] },
	[`POST /management/v1/table/${TABLE}/policy/describe`]: {
		kind: 'table',
		id: decodeURIComponent(TABLE),
		set: false,
	},
};

const BOB = 'user:dex~bob';
const WRITER = { source: BOB, target: 'table:db1$t', relation: 'writer' };
const WAREHOUSE_GRANTS = 'POST /management/v1/warehouse/db1/access/graph';
const BOB_IN_WAREHOUSE = accessGraph('warehouse:db1', [
	{ source: BOB, target: 'warehouse:db1', relation: 'reader' },
]);

/** Bob reads the table through a grant on its warehouse. */
const BOB_READS = { can_get_metadata: [BOB], can_read_data: [BOB] };

/** What the catalog lists for the table: alice, who owns it, and `others` for each action named. */
const acl = (others: Record<string, string[]>): Body => ({
	object: 'table:db1$t',
	grants: [
		'can_get_metadata',
		'can_read_data',
		'can_write_data',
		'can_drop',
		'can_maintain',
		'can_grant_reader',
	].map((relation) => ({ relation, users: ['user:alice', ...(others[relation] ?? [])] })),
});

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

const bodiesTo = async (page: Page, path: string): Promise<unknown[]> =>
	(await calls(page)).filter((c) => c.path === path).map((c) => c.body);

const written = (relation: string, granted: boolean): Body => ({
	object: 'table:db1$t',
	user: BOB,
	relation,
	granted,
	changed: true,
});

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await seed(page, {
		...DETAIL_ROUTES,
		'GET /management/v1/warehouses/db1': warehouse('db1'),
		[`POST ${TABLE_ACCESS}/list`]: acl(BOB_READS),
		[`POST ${TABLE_ACCESS}/graph`]: accessGraph('table:db1$t', [
			{ source: 'user:alice', target: 'table:db1$t', relation: 'owner' },
		]),
		[WAREHOUSE_GRANTS]: BOB_IN_WAREHOUSE,
		'POST /management/v1/warehouse/db1/managed-access/describe': {
			object: 'warehouse:db1',
			managed_access: false,
		},
		'POST /management/v1/projects/acme/access/graph': accessGraph('project:acme', []),
	});
});

test('access is given from a button, and the list then says what the person can do', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'access' }).click();
	const people = peopleOn(page, 'table');
	await expectPerson(people, 'dex~bob', {
		can: ['See', 'Read'],
		through: 'Reader of warehouse db1',
	});
	await seed(page, {
		[`POST ${TABLE_ACCESS}/grant`]: written('writer', true),
		[`POST ${TABLE_ACCESS}/list`]: acl({ ...BOB_READS, can_write_data: [BOB] }),
		[`POST ${TABLE_ACCESS}/graph`]: accessGraph('table:db1$t', [
			{ source: 'user:alice', target: 'table:db1$t', relation: 'owner' },
			WRITER,
		]),
	});
	await giveAccess(page, { who: 'dex~bob', level: 'Writer' });
	await expect(page.getByTestId('access-outcome')).toHaveText(
		'dex~bob is now a writer of this table.',
	);
	await expectPerson(people, 'dex~bob', {
		can: ['See', 'Read', 'Write'],
		through: 'Writer of this table +1',
	});
	expect(await bodiesTo(page, `${TABLE_ACCESS}/grant`)).toEqual([
		{ user: 'dex~bob', relation: 'writer' },
	]);
});

test('a grant that nothing confirms keeps its question open, over what was read before', async ({
	page,
}) => {
	await page.clock.install();
	await page.goto('/projects/acme/tables/db1%24t?tab=access');
	// Not by its role, which the open dialog hides.
	const bob = page.locator('tr[data-key="dex~bob"]');
	await expect(bob).toContainText('Reader of warehouse db1');
	// The list is made of several requests, and one of them gets no answer.
	const down = { status: 503, body: { detail: 'Service Unavailable' } };
	await seed(page, { [`POST ${TABLE_ACCESS}/grant`]: down, [WAREHOUSE_GRANTS]: down });
	// What was read within the last second is not read again.
	await page.clock.fastForward('00:10');
	await giveAccess(page, { who: 'dex~bob', level: 'Writer' });
	const dialog = page.getByRole('dialog');
	const outOfDate = page.getByTestId('out-of-date');
	await expect(outOfDate).toBeVisible();
	await expect(dialog.getByRole('alert')).toHaveText(
		'Whether writer was given is not confirmed, because the catalog failed (HTTP 503).',
	);
	await expect(bob).toContainText('Reader of warehouse db1');

	await seed(page, {
		[`POST ${TABLE_ACCESS}/grant`]: written('writer', true),
		[WAREHOUSE_GRANTS]: BOB_IN_WAREHOUSE,
	});
	// The list is read again by itself. More than once, because a read can be under way as the clock moves.
	await expect(async () => {
		await page.clock.fastForward('00:30');
		await expect(outOfDate).toHaveCount(0, { timeout: 1000 });
	}).toPass();
	await dialog.getByRole('button', { name: 'Give access' }).click();
	await expect(page.getByTestId('access-outcome')).toHaveText(
		'dex~bob is now a writer of this table.',
	);
});

test('a person lets another tag a table’s versions without reading its data', async ({ page }) => {
	await seed(page, { [`POST ${TABLE_ACCESS}/grant`]: written('tagger', true) });
	let answer = (): void => {};
	const held = new Promise<void>((resolve) => (answer = resolve));
	await page.route(`**/api/catalog${TABLE_ACCESS}/grant`, async (route) => {
		await held;
		await route.fallback();
	});
	await page.goto('/projects/acme/tables/db1%24t?tab=access');
	await page.getByRole('button', { name: 'Give access', exact: true }).click();
	const dialog = page.getByRole('dialog');
	// Few people need these, so the dialog shows them on request.
	await expect(dialog.getByRole('radio', { name: /^Tagger/ })).toHaveCount(0);
	await dialog.getByRole('button', { name: 'Cancel' }).click();
	await expect(dialog).toHaveCount(0);
	await giveAccess(page, { who: 'dex~bob', level: 'Tagger', rare: true });
	// The form can name someone else while the first of the two grants is out.
	await pasteSubject(page, dialog, 'Person or role', 'dex~carol');
	answer();
	await expect(page.getByTestId('access-outcome')).toHaveText(
		'dex~bob is now a describer and a tagger of this table.',
	);
	// `tagger` alone would not let its holder see the table.
	expect(await bodiesTo(page, `${TABLE_ACCESS}/grant`)).toEqual([
		{ user: 'dex~bob', relation: 'describer' },
		{ user: 'dex~bob', relation: 'tagger' },
	]);
});

test('access is taken back on the person’s row, which asks first and says what they keep through another grant', async ({
	page,
}) => {
	await seed(page, {
		[`POST ${TABLE_ACCESS}/list`]: acl({ ...BOB_READS, can_write_data: [BOB] }),
		[`POST ${TABLE_ACCESS}/graph`]: accessGraph('table:db1$t', [WRITER]),
		[`POST ${TABLE_ACCESS}/revoke`]: written('writer', false),
	});
	await page.goto('/projects/acme/tables/db1%24t?tab=access');
	const people = peopleOn(page, 'table');
	await people.locator('tr[data-key="dex~bob"]').click();
	// Bob's other grant is on the warehouse, so it is not to be taken back here.
	const takeBack = page.getByTestId('access-why').getByRole('button', { name: /^Take back/ });
	await expect(takeBack).toHaveText('Take back writer');
	await takeBack.click();
	const question = page.getByRole('alertdialog', {
		name: 'Take back writer on table db1 › t from dex~bob?',
	});
	await expect(question).toContainText(
		'They can no longer write this table. They can still see and read it, as reader of warehouse db1.',
	);
	await question.getByRole('button', { name: 'Cancel' }).click();
	await expect(question).toHaveCount(0);
	expect(await bodiesTo(page, `${TABLE_ACCESS}/revoke`)).toEqual([]);

	await seed(page, {
		[`POST ${TABLE_ACCESS}/list`]: acl(BOB_READS),
		[`POST ${TABLE_ACCESS}/graph`]: accessGraph('table:db1$t', []),
	});
	await takeBack.click();
	await question.getByRole('button', { name: 'Take back' }).click();
	await expect(page.getByTestId('access-outcome')).toHaveText(
		'dex~bob is no longer a writer of this table.',
	);
	await expectPerson(people, 'dex~bob', {
		can: ['See', 'Read'],
		through: 'Reader of warehouse db1',
	});
	expect(await bodiesTo(page, `${TABLE_ACCESS}/revoke`)).toEqual([
		{ user: 'dex~bob', relation: 'writer' },
	]);
});

test('a person is shown by their name, else by their email, and the copy control gives their key', async ({
	context,
	page,
}) => {
	const [named, mailed] = ['dex~1b6e2f5a-7c4d-4e9b-9f1a-2d3c4b5a6e7f', 'dex~5d0c'];
	await context.grantPermissions(['clipboard-read', 'clipboard-write']);
	await seed(page, {
		[`POST ${TABLE_ACCESS}/list`]: acl({
			...BOB_READS,
			can_get_metadata: [BOB, `user:${named}`, `user:${mailed}`],
		}),
	});
	await page.request.post(`${MOCK_CATALOG}/__mock/names`, {
		data: {
			bearer: token,
			names: {
				[named]: { display_name: 'Bob Berg', email: 'bob@x.se' },
				[mailed]: { display_name: null, email: 'carol@x.se' },
			},
		},
	});
	await page.goto('/projects/acme/tables/db1%24t?tab=access');
	const people = peopleOn(page, 'table');
	// `alice` is no key, so she is shown as she is and the catalog is not asked for her name.
	await expect(people.locator('tr[data-key]').locator('td:first-child')).toHaveText([
		'alice',
		'dex~bob',
		'Bob Berg',
		'carol@x.se',
	]);
	await people.getByRole('button', { name: 'Why Bob Berg can reach this table' }).click();
	const why = page.getByTestId('access-why');
	await expect(why).toContainText(`Signs in as ${named}`);
	await why.getByRole('button', { name: `Copy ${named}` }).click();
	await expect(why.getByRole('button', { name: `Copied ${named}` })).toBeVisible();
	expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(named);
	// Each key is asked about once: the two here, and Bob's of the grant on the warehouse.
	const asked = (await bodiesTo(page, '/management/v1/principals/names')) as { keys: string[] }[];
	expect(asked.flatMap(({ keys }) => keys).sort()).toEqual([named, mailed, 'dex~bob'].sort());
});
