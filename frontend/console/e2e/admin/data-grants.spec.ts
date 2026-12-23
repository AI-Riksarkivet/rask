import { expect, test, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { tableStats } from '../table-stats';

// Granting and revoking access on a table's Access tab.

type Body = Record<string, unknown>;

const TABLE = 'db1%24t'; // `db1$t` in a URL

const DESCRIBE = {
	version: 1,
	location: 's3://lance-catalog/db1$t',
	schema: { fields: [{ name: 'id', type: { type: 'int64' }, nullable: false }] },
};

const ACL = {
	object: 'table:db1$t',
	grants: [
		{ relation: 'can_read_data', users: ['user:alice'] },
		{ relation: 'can_write_data', users: ['user:alice'] },
	],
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
		...DETAIL_ROUTES,
		[`POST /management/v1/table/${TABLE}/access/list`]: ACL,
		[`POST /management/v1/table/${TABLE}/access/grant`]: {
			object: 'table:db1$t',
			user: 'user:bob',
			relation: 'reader',
			granted: true,
			changed: true,
		},
		[`POST /management/v1/table/${TABLE}/access/revoke`]: {
			object: 'table:db1$t',
			user: 'user:bob',
			relation: 'writer',
			granted: false,
			changed: true,
		},
	});
});

test('grant writes a base access level and shows the result', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'access' }).click();
	const effective = page.getByTestId('grants-effective');
	await effective.getByRole('button', { name: /^Who can do each action/ }).click();
	await expect(effective.getByRole('table')).toContainText('can_read_data');
	// The table's project is unknown here, so there is no list of people and "Grant to" is a plain text field.
	await page.getByRole('textbox', { name: 'Grant to', exact: true }).fill('bob');
	await page.getByLabel('Access level to grant').click();
	await page.getByRole('option', { name: 'reader', exact: true }).click();
	await page.getByRole('button', { name: 'Grant', exact: true }).click();
	await expect(page.getByTestId('grant-result')).toContainText('granted to');
	expect(await callTo(page, `/management/v1/table/${TABLE}/access/grant`)).toMatchObject({
		method: 'POST',
		body: { user: 'bob', relation: 'reader' },
	});
	// The table is still there after the grant has made the page read it again.
	await expect(effective.getByRole('table')).toContainText('can_write_data');
});

test('a person lets another tag a table’s versions without reading its data', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t?tab=access');
	await page.getByRole('textbox', { name: 'Grant to', exact: true }).fill('bob');
	await page.getByLabel('Access level to grant').click();
	await page.getByRole('option', { name: /may create and move version tags/ }).click();
	await page.getByRole('button', { name: 'Grant', exact: true }).click();
	await expect(page.getByTestId('grant-result')).toContainText('tagger + describer granted to');
	// `tagger` alone would not let its holder see the table.
	const granted = (await calls(page))
		.filter((c) => c.path === `/management/v1/table/${TABLE}/access/grant`)
		.map((c) => (c.body as Body).relation);
	expect(granted).toEqual(['describer', 'tagger']);
});

test('a revoke asks first and says what the person loses, then hits the revoke endpoint', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'access' }).click();
	await page.getByRole('textbox', { name: 'Grant to', exact: true }).fill('bob');
	await page.getByLabel('Access level to grant').click();
	await page.getByRole('option', { name: 'writer', exact: true }).click();
	await page.getByRole('button', { name: 'Revoke', exact: true }).click();
	const question = page.getByRole('alertdialog', { name: 'Revoke writer on table db1 › t?' });
	await expect(question).toContainText(
		'bob loses what this grant gives. What another grant, a role or a level above gives them stays.',
	);
	await question.getByRole('button', { name: 'Cancel' }).click();
	await expect(question).toHaveCount(0);
	expect(await callTo(page, `/management/v1/table/${TABLE}/access/revoke`)).toBeUndefined();
	await page.getByRole('button', { name: 'Revoke', exact: true }).click();
	await question.getByRole('button', { name: 'Revoke' }).click();
	await expect(page.getByTestId('grant-result')).toContainText('revoked from');
	expect(await callTo(page, `/management/v1/table/${TABLE}/access/revoke`)).toMatchObject({
		method: 'POST',
		body: { user: 'bob', relation: 'writer' },
	});
	expect(await callTo(page, `/management/v1/table/${TABLE}/access/grant`)).toBeUndefined();
});

const BOB_KEY = 'dex~1b6e2f5a-7c4d-4e9b-9f1a-2d3c4b5a6e7f';
const BOB = `user:${BOB_KEY}`;

test('a principal is shown by the name the catalog keeps, and its copy control puts its key on the clipboard', async ({
	context,
	page,
}) => {
	await context.grantPermissions(['clipboard-read', 'clipboard-write']);
	await seed(page, {
		[`POST /management/v1/table/${TABLE}/access/list`]: {
			object: 'table:db1$t',
			grants: [{ relation: 'can_read_data', users: [BOB, 'user:alice'] }],
		},
	});
	await page.request.post(`${MOCK_CATALOG}/__mock/names`, {
		data: { bearer: token, names: { [BOB_KEY]: { display_name: 'Bob Berg', email: 'bob@x.se' } } },
	});
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'access' }).click();
	await page.getByRole('button', { name: /^Who can do each action/ }).click();
	const holders = page.getByRole('row', { name: /can_read_data/ });
	await expect(holders).toContainText('Bob Berg');
	await expect(holders).not.toContainText(BOB_KEY);
	// `alice` is no valid key, so it is shown as it is and the catalog is not asked for a name.
	await expect(holders).toContainText('alice');
	await holders.getByRole('button', { name: `Copy ${BOB_KEY}` }).click();
	await expect(holders.getByRole('button', { name: `Copied ${BOB_KEY}` })).toBeVisible();
	expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(BOB_KEY);
	const asked = (await calls(page)).filter((c) => c.path === '/management/v1/principals/names');
	expect(asked.map((c) => c.body)).toEqual([{ keys: [BOB_KEY] }]);
});
