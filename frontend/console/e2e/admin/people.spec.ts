import { expect, test, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { pasteSubject } from '../principal-field';

// A project's Members and Roles pages (FE-025): each principal by the name the catalog keeps, with its
// key to copy, a machine by its ServiceAccount's name; each write through the members and role doors,
// asserted through the mock catalog's per-bearer ledger; and every write control rendered only where
// the reader's batch self-view allows it, none on what git declares, and none, said in words, when the
// self-view did not answer.

type Body = Record<string, unknown>;

const GINA = 'dex~gina';
const OLLE = 'dex~olle';
const SA = 'kubernetes~system:serviceaccount:rask:rask-operator';
const ROLE = '6f1c2b8e-1d2a-4c3b-9e8f-0a1b2c3d4e5f';
const GIT_ROLE = '0e9d8c7b-6a5f-4e3d-8c2b-1a0f9e8d7c6b';

const role = (id: string, name: string, managed_by: 'git' | 'self', assignees?: string[]) => ({
	id,
	project: 'acme',
	name,
	description: managed_by === 'git' ? 'declared by the platform' : 'curate the gold tables',
	created_at: '2026-12-01T00:00:00Z',
	created_by: 'user:dex~e2e',
	managed_by,
	...(assignees ? { assignees } : {}),
});

const MEMBERS = {
	grantable: ['admin', 'member'],
	members: [
		{ user: `user:${GINA}`, relation: 'member', managed_by: 'self' },
		{ user: `user:${OLLE}`, relation: 'admin', managed_by: 'git' },
		{
			user: 'user:kubernetes~system%3Aserviceaccount%3Arask%3Arask-operator',
			relation: 'member',
			managed_by: 'self',
		},
	],
};

let token: string;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

const deny = async (page: Page, actions: string[]): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/permissions`, {
		data: { bearer: token, deny: actions },
	});
};

const callsTo = async (page: Page, path: string): Promise<Body[]> => {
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
		'GET /management/v1/projects/acme/members': MEMBERS,
		'PUT /management/v1/projects/acme/members': MEMBERS,
		'DELETE /management/v1/projects/acme/members': MEMBERS,
		'GET /management/v1/projects/acme/roles': {
			roles: [role(ROLE, 'stewards', 'self'), role(GIT_ROLE, 'platform', 'git')],
		},
		'POST /management/v1/projects/acme/roles': role(
			'7a7a7a7a-0000-4000-8000-000000000001',
			'auditors',
			'self',
		),
		[`GET /management/v1/projects/acme/roles/${ROLE}`]: role(ROLE, 'stewards', 'self', [
			`user:${GINA}`,
		]),
		[`PUT /management/v1/projects/acme/roles/${ROLE}/assignees`]: role(ROLE, 'stewards', 'self', [
			`user:${GINA}`,
		]),
		[`DELETE /management/v1/projects/acme/roles/${ROLE}/assignees`]: role(
			ROLE,
			'stewards',
			'self',
			[],
		),
		[`DELETE /management/v1/projects/acme/roles/${ROLE}`]: {
			role: role(ROLE, 'stewards', 'self'),
			tuples_revoked: 3,
		},
		[`GET /management/v1/projects/acme/roles/${GIT_ROLE}`]: role(GIT_ROLE, 'platform', 'git', [
			`user:${OLLE}`,
		]),
		'POST /management/v1/principals/search': {
			principals: [
				{ principal: 'dex~nils', display_name: 'Nils Holm', email: 'nils@x.se', kind: 'person' },
			],
		},
	});
	await page.request.post(`${MOCK_CATALOG}/__mock/names`, {
		data: {
			bearer: token,
			names: {
				[GINA]: { display_name: 'Gina Ek', email: 'gina@x.se' },
				[OLLE]: { display_name: 'Olle Ås', email: null },
			},
		},
	});
});

test('Members lists each principal by name with its key to copy, and adds, changes and removes through the members door', async ({
	page,
}) => {
	await page.goto('/projects/acme');
	await page.getByRole('link', { name: 'Members', exact: true }).click();
	await expect(page).toHaveURL('/projects/acme/members');
	await expect(page.getByRole('heading', { level: 1 })).toHaveText('Members');

	const rows = page.getByTestId('member-row');
	const gina = rows.filter({ hasText: 'Gina Ek' });
	await expect(gina).toContainText('member');
	await expect(gina).not.toContainText(GINA);
	await expect(gina.getByRole('button', { name: `Copy ${GINA}` })).toBeVisible();
	// A machine by its ServiceAccount's name, its key behind the copy control; no name is asked for it.
	const machine = rows.filter({ hasText: 'rask-operator' });
	await expect(machine.getByRole('button', { name: `Copy ${SA}` })).toBeVisible();
	await expect(machine).not.toContainText('system:serviceaccount');
	const asked = (await callsTo(page, '/management/v1/principals/names')).flatMap(
		(c) => (c.body as { keys: string[] }).keys,
	);
	expect(asked).not.toContain(SA);
	expect(new Set(asked).size).toBe(asked.length);

	// What the reader may do here was asked once, for the project, in one batch.
	const judged = await callsTo(page, '/management/v1/access/my-permissions');
	expect(judged).toHaveLength(1);
	expect(judged[0]?.body).toEqual({
		items: [{ kind: 'project', id: 'acme', relations: ['can_grant_admin', 'can_grant_member'] }],
	});

	// Add, found in the directory by name.
	// The design system's combobox: found by name in the directory, picked from its list.
	await page.getByRole('combobox', { name: 'Member to add', exact: true }).click();
	await page.getByLabel('Member to add: search').fill('nils');
	await page.getByRole('option', { name: /Nils Holm/ }).click();
	await expect(page.getByRole('combobox', { name: 'Member to add', exact: true })).toHaveText(
		'dex~nils',
	);
	await page.getByRole('button', { name: 'Add member' }).click();
	await expect(page.getByTestId('members-message')).toHaveText('Added dex~nils as member.');

	// Change rung: the other rung granted, then this one revoked.
	await gina.getByRole('button', { name: `Make ${GINA} admin` }).click();
	await expect(page.getByTestId('members-message')).toHaveText('Changed to admin.');

	await gina.getByRole('button', { name: `Remove ${GINA} as member` }).click();
	await expect(page.getByTestId('members-message')).toHaveText('Removed the member access.');

	const puts = (await callsTo(page, '/management/v1/projects/acme/members')).filter(
		(c) => c.method !== 'GET',
	);
	expect(puts.map((c) => [c.method, c.body])).toEqual([
		['PUT', { user: 'dex~nils', relation: 'member' }],
		['PUT', { user: `user:${GINA}`, relation: 'admin' }],
		['DELETE', { user: `user:${GINA}`, relation: 'member' }],
		['DELETE', { user: `user:${GINA}`, relation: 'member' }],
	]);

	// The bell names the principal with its key to copy.
	await page.getByRole('button', { name: /^Activity/ }).click();
	const entry = page
		.locator('[data-slot="activity-entry"]')
		.filter({ hasText: 'Make Gina Ek admin' });
	await expect(entry.getByRole('button', { name: `Copy ${GINA}` })).toBeVisible();
});

test('a member git declares is marked so and offers no write control', async ({ page }) => {
	await page.goto('/projects/acme/members');
	const olle = page.getByTestId('member-row').filter({ hasText: 'Olle Ås' });
	await expect(olle).toContainText('Declared in git');
	await expect(olle.getByRole('button', { name: /^(Make|Remove) / })).toHaveCount(0);
	// Its neighbour, not declared, keeps its controls: the page did judge the reader allowed.
	const gina = page.getByTestId('member-row').filter({ hasText: 'Gina Ek' });
	await expect(gina.getByRole('button', { name: `Remove ${GINA} as member` })).toBeVisible();
});

test('Roles lists, creates, fills, empties and deletes through the role doors, and a role git declares offers nothing', async ({
	page,
}) => {
	await page.goto('/projects/acme/roles');
	await expect(page.getByRole('heading', { level: 1 })).toHaveText('Roles');
	const stewards = page.getByTestId('role-row').filter({ hasText: 'stewards' });
	const platform = page.getByTestId('role-row').filter({ hasText: 'platform' });
	await expect(platform).toContainText('Declared in git');
	await expect(platform.getByRole('button', { name: 'Delete role platform' })).toHaveCount(0);
	await platform.getByRole('button', { name: 'platform', exact: true }).click();
	await expect(platform.getByTestId('assignee')).toContainText('Olle Ås');
	await expect(platform.getByRole('button', { name: /^Remove / })).toHaveCount(0);
	await expect(platform.getByRole('form')).toHaveCount(0);

	await page.getByLabel('Role name').fill('auditors');
	await page.getByRole('button', { name: 'Create role' }).click();
	await expect(page.getByTestId('roles-message')).toHaveText('Created role auditors.');

	await stewards.getByRole('button', { name: 'stewards', exact: true }).click();
	await expect(stewards.getByTestId('assignee')).toContainText('Gina Ek');
	await pasteSubject(page, stewards, 'Principal to add to role stewards', OLLE);
	await stewards.getByRole('button', { name: 'Add', exact: true }).click();
	await expect(stewards).toContainText('Added to role stewards.');
	await stewards.getByRole('button', { name: `Remove ${GINA} from role stewards` }).click();
	await expect(stewards).toContainText('Removed from role stewards.');

	await stewards.getByRole('button', { name: 'Delete role stewards' }).click();
	await page.getByRole('alertdialog').getByRole('button', { name: 'Delete' }).click();
	await expect(page.getByTestId('roles-message')).toHaveText(
		'Deleted role stewards (3 grants revoked).',
	);

	expect(
		(await callsTo(page, '/management/v1/projects/acme/roles'))
			.filter((c) => c.method === 'POST')
			.map((c) => c.body),
	).toEqual([{ name: 'auditors' }]);
	expect(
		(await callsTo(page, `/management/v1/projects/acme/roles/${ROLE}/assignees`)).map((c) => [
			c.method,
			c.body,
		]),
	).toEqual([
		['PUT', { user: OLLE }],
		['DELETE', { user: `user:${GINA}` }],
	]);
	expect(
		(await callsTo(page, `/management/v1/projects/acme/roles/${ROLE}`)).filter(
			(c) => c.method === 'DELETE',
		),
	).toHaveLength(1);
});

test('a reader the self-view refuses sees the people and no write control', async ({ page }) => {
	await deny(page, [
		'can_grant_admin',
		'can_grant_member',
		'can_create_role',
		'can_read_assignments',
	]);
	// The names door names a plain member only role assignees, themselves, and the members of projects
	// they are a security admin of: Gina is in role stewards, so her name is this reader's to see, and
	// the ServiceAccount, in no role, is named from its key alone.
	await page.request.post(`${MOCK_CATALOG}/__mock/names`, {
		data: { bearer: token, names: { [GINA]: { display_name: 'Gina Ek', email: null } } },
	});
	await page.goto('/projects/acme/members');
	await expect(page.getByTestId('member-row').filter({ hasText: 'Gina Ek' })).toBeVisible();
	await expect(page.getByTestId('member-row').filter({ hasText: 'rask-operator' })).toBeVisible();
	await expect(page.getByRole('button', { name: /^(Make|Remove) / })).toHaveCount(0);
	await expect(page.getByLabel('Member to add')).toHaveCount(0);
	await expect(page.getByTestId('permissions-unanswered')).toHaveCount(0);

	await page.goto('/projects/acme/roles');
	const stewards = page.getByTestId('role-row').filter({ hasText: 'stewards' });
	await stewards.getByRole('button', { name: 'stewards', exact: true }).click();
	await expect(stewards.getByTestId('assignee')).toContainText('Gina Ek');
	await expect(page.getByRole('button', { name: /^(Remove|Delete role) / })).toHaveCount(0);
	await expect(page.getByLabel('Role name')).toHaveCount(0);
});

test('an unanswered self-view offers no write control, and says so', async ({ page }) => {
	await seed(page, {
		'POST /management/v1/access/my-permissions': { status: 503, body: { detail: 'openfga down' } },
	});
	await page.goto('/projects/acme/members');
	await expect(page.getByTestId('permissions-unanswered')).toContainText(
		'What you may change here could not be read (HTTP 503: openfga down), so no write control is offered.',
	);
	await expect(page.getByTestId('member-row').filter({ hasText: 'Gina Ek' })).toBeVisible();
	await expect(page.getByRole('button', { name: /^(Make|Remove) / })).toHaveCount(0);
	await expect(page.getByLabel('Member to add')).toHaveCount(0);
});

test('Members, Roles and Access use the width at 1440 px, and their body text is at least 13 px', async ({
	page,
}) => {
	await page.setViewportSize({ width: 1440, height: 900 });
	for (const [path, region] of [
		['/projects/acme/members', 'project-members'],
		['/projects/acme/roles', 'project-roles'],
		['/projects/acme/access', 'access-grants'],
	] as const) {
		await page.goto(path);
		const content = page.getByTestId(region);
		await expect(content).toBeVisible();
		// The page's column spans the content area less its padding, with no narrow cap.
		const [column, main] = await Promise.all([
			content.boundingBox(),
			page.locator('#main-content').boundingBox(),
		]);
		expect(column!.width, path).toBeGreaterThan(main!.width - 80);
		// Body text: every paragraph and table cell that holds words. Uppercase labels and table heads
		// are labels, not body, and keep the design system's label size.
		const small = await content.evaluate((root) =>
			[...root.querySelectorAll('p, td, li')]
				.filter((el) => el.textContent?.trim())
				.map((el) => ({
					text: el.textContent!.trim().slice(0, 40),
					px: parseFloat(getComputedStyle(el).fontSize),
				}))
				.filter((t) => t.px < 13),
		);
		expect(small, path).toEqual([]);
	}
});
