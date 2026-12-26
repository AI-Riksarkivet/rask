import { expect, test, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { pasteSubject } from '../principal-field';

test.use({ timezoneId: 'UTC' });

// A project's Members and Roles pages. They offer a write only where `access/my-permissions` allows it, and never on what
// git declares.

type Body = Record<string, unknown>;

const GINA = 'dex~gina';
const OLLE = 'dex~olle';
const SA = 'kubernetes~system:serviceaccount:rask:rask-operator';
const ROLE = '6f1c2b8e-1d2a-4c3b-9e8f-0a1b2c3d4e5f';
const GIT_ROLE = '0e9d8c7b-6a5f-4e3d-8c2b-1a0f9e8d7c6b';

const role = (id: string, name: string, managed_by: 'git' | 'self', people: Body = {}) => ({
	id,
	project: 'acme',
	name,
	description: managed_by === 'git' ? 'declared by the platform' : 'curate the gold tables',
	created_at: '2023-12-01T00:00:00Z',
	created_by: 'user:dex~e2e',
	managed_by,
	...people,
});

const holder = (key: string, since = '2023-12-02T10:15:00Z') => ({ user: `user:${key}`, since });

const MEMBERS = {
	grantable: ['admin', 'member'],
	members: [
		{
			user: `user:${GINA}`,
			relation: 'member',
			managed_by: 'self',
			since: '2023-12-03T10:15:00Z',
		},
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
		[`GET /management/v1/projects/acme/roles/${ROLE}`]: role(ROLE, 'stewards', 'self', {
			assignees: [holder(GINA, '2023-12-04T10:15:00Z')],
			owners: [holder(OLLE, '2023-12-05T10:15:00Z')],
		}),
		[`PUT /management/v1/projects/acme/roles/${ROLE}/assignees`]: role(ROLE, 'stewards', 'self', {
			assignees: [holder(GINA, '2023-12-04T10:15:00Z')],
			owners: [holder(OLLE, '2023-12-05T10:15:00Z')],
		}),
		[`DELETE /management/v1/projects/acme/roles/${ROLE}/assignees`]: role(ROLE, 'stewards', 'self'),
		[`PUT /management/v1/projects/acme/roles/${ROLE}/owners`]: role(ROLE, 'stewards', 'self'),
		[`DELETE /management/v1/projects/acme/roles/${ROLE}/owners`]: {
			status: 409,
			body: { detail: 'the catalog keeps this owner' },
		},
		[`PUT /management/v1/projects/acme/roles/${ROLE}/description`]: role(ROLE, 'stewards', 'self'),
		[`DELETE /management/v1/projects/acme/roles/${ROLE}`]: {
			role: role(ROLE, 'stewards', 'self'),
			tuples_revoked: 3,
		},
		[`GET /management/v1/projects/acme/roles/${GIT_ROLE}`]: role(GIT_ROLE, 'platform', 'git', {
			assignees: [holder(OLLE)],
			owners: [holder(GINA)],
		}),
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
	await expect(gina).toContainText('Member');
	await expect(
		gina.getByRole('cell', { name: '3 Dec 2023', exact: true }).locator('time'),
	).toHaveAttribute('title', '2023-12-03 10:15:00 UTC');
	await expect(gina).not.toContainText(GINA);
	await expect(gina.getByRole('button', { name: `Copy ${GINA}` })).toBeVisible();
	// A ServiceAccount's name is in its key, so the catalog is not asked for it.
	const machine = rows.filter({ hasText: 'rask-operator' });
	await expect(machine.getByRole('button', { name: `Copy ${SA}` })).toBeVisible();
	await expect(machine).not.toContainText('system:serviceaccount');
	const asked = (await callsTo(page, '/management/v1/principals/names')).flatMap(
		(c) => (c.body as { keys: string[] }).keys,
	);
	expect(asked).not.toContain(SA);
	expect(new Set(asked).size).toBe(asked.length);

	// One request asks for everything that the page needs to know.
	const judged = (await callsTo(page, '/management/v1/access/my-permissions'))
		// The Overview, where the visit started, asks this for its labels.
		.filter((c) => !JSON.stringify(c.body).includes('can_administer'));
	expect(judged).toHaveLength(1);
	expect(judged[0]?.body).toEqual({
		items: [{ kind: 'project', id: 'acme', relations: ['can_grant_admin', 'can_grant_member'] }],
	});

	// Search by name in the directory.
	await page.getByRole('combobox', { name: 'Member to add', exact: true }).click();
	await page.getByLabel('Member to add: search').fill('nils');
	await page.getByRole('option', { name: /Nils Holm/ }).click();
	await expect(page.getByRole('combobox', { name: 'Member to add', exact: true })).toHaveText(
		'dex~nils',
	);
	await page.getByRole('button', { name: 'Add member' }).click();
	await expect(page.getByTestId('members-message')).toHaveText('Added dex~nils as member.');

	// The new level is granted before the old one is revoked.
	await gina.getByRole('button', { name: `Make ${GINA} admin` }).click();
	const question = page.getByRole('alertdialog');
	await expect(question).toContainText('Change from member to admin of project acme?');
	await expect(question).toContainText(
		'can then manage its people, roles and warehouses, and read, change and drop every table in it.',
	);
	await question.getByRole('button', { name: 'Make admin' }).click();
	await expect(page.getByTestId('members-message')).toHaveText('Gina Ek is admin now.');

	await gina.getByRole('button', { name: `Remove ${GINA} as member` }).click();
	await expect(question).toContainText('Remove the member access to project acme?');
	await expect(question).toContainText('no longer sees the project and its roles as a member.');
	await question.getByRole('button', { name: 'Remove' }).click();
	await expect(page.getByTestId('members-message')).toHaveText('Removed Gina Ek as member.');

	const puts = (await callsTo(page, '/management/v1/projects/acme/members')).filter(
		(c) => c.method !== 'GET',
	);
	expect(puts.map((c) => [c.method, c.body])).toEqual([
		['PUT', { user: 'dex~nils', relation: 'member' }],
		['PUT', { user: `user:${GINA}`, relation: 'admin' }],
		['DELETE', { user: `user:${GINA}`, relation: 'member' }],
		['DELETE', { user: `user:${GINA}`, relation: 'member' }],
	]);

	await page.getByRole('button', { name: /^Activity/ }).click();
	const entry = page
		.locator('[data-slot="activity-center-entry"]')
		.filter({ hasText: 'Make Gina Ek admin' });
	await expect(entry.getByRole('button', { name: `Copy ${GINA}` })).toBeVisible();
});

test('a change of level is finished in the project it was asked for, though the page shows another by then', async ({
	page,
}) => {
	const project = (name: string) => ({ project: name, warehouses: [], admins: [] });
	await seed(page, {
		'GET /management/v1/projects': { projects: [project('acme'), project('beta')] },
	});
	const members = '/api/catalog/management/v1/projects/acme/members';
	let answer = (): void => {};
	const held = new Promise<void>((resolve) => (answer = resolve));
	await page.route(`**${members}`, async (route) => {
		if (route.request().method() === 'PUT') await held;
		await route.fallback();
	});
	await page.goto('/projects/beta/members');
	await page.getByTestId('project-switcher').click();
	await page.getByRole('menuitem', { name: 'acme' }).click();
	await page.getByRole('link', { name: 'Members', exact: true }).click();
	await page.getByRole('button', { name: `Make ${GINA} admin` }).click();
	await page.getByRole('alertdialog').getByRole('button', { name: 'Make admin' }).click();
	// In one step, as from the browser's list of earlier pages, so that the page is kept and shows the other project.
	await page.evaluate(() => history.go(-2));
	// The address changes before the page does.
	await expect(page.getByTestId('project-switcher')).toContainText('beta');

	const revoke = page.waitForRequest((request) => request.method() === 'DELETE');
	answer();
	expect(new URL((await revoke).url()).pathname).toBe(members);
});

test('a member git declares is marked so and offers no write control', async ({ page }) => {
	await page.goto('/projects/acme/members');
	const olle = page.getByTestId('member-row').filter({ hasText: 'Olle Ås' });
	await expect(olle).toContainText('Declared in git');
	await expect(olle.getByRole('button', { name: /^(Make|Remove) / })).toHaveCount(0);
	// Gina's row keeps its buttons, so Olle's lack them because of git and not because the reader may not write.
	const gina = page.getByTestId('member-row').filter({ hasText: 'Gina Ek' });
	await expect(gina.getByRole('button', { name: `Remove ${GINA} as member` })).toBeVisible();
});

test('a closed role says who is in it, and its link opens it', async ({ page }) => {
	const crowd = ['dex~a', 'dex~b', 'dex~c', 'dex~d', GINA].map((key) => holder(key));
	await seed(page, {
		[`GET /management/v1/projects/acme/roles/${ROLE}`]: role(ROLE, 'stewards', 'self', {
			assignees: crowd,
		}),
		[`GET /management/v1/projects/acme/roles/${GIT_ROLE}`]: role(GIT_ROLE, 'platform', 'git'),
	});
	await page.goto('/projects/acme/roles');
	const row = (name: string) => page.getByTestId('role-row').filter({ hasText: name });
	await expect(row('stewards').getByTestId('role-line')).toHaveText('dex~a, dex~b and 3 more');
	await expect(row('platform').getByTestId('role-line')).toHaveText('Nobody yet');
	await expect(page.getByTestId('assignee').first()).toBeHidden();
	await page.goto(`/projects/acme/roles?role=${ROLE}`);
	await expect(row('stewards').getByTestId('assignee').first()).toBeVisible();
	await expect(row('platform').getByRole('button').first()).toHaveAttribute(
		'aria-expanded',
		'false',
	);
});

test('New role makes the role and puts in the people picked, and the next try adds only who is missing', async ({
	page,
}) => {
	const made = role('7a7a7a7a-0000-4000-8000-000000000001', 'auditors', 'self');
	const people = `/management/v1/projects/acme/roles/${made.id}/assignees`;
	await seed(page, { [`PUT ${people}`]: { status: 503, body: { detail: 'Service Unavailable' } } });
	await page.goto('/projects/acme/roles');
	await page.getByRole('button', { name: 'New role' }).click();
	const dialog = page.getByRole('dialog', { name: 'New role' });
	await dialog.getByLabel('Role name').fill('stewards');
	await expect(dialog).toContainText('This project has a role stewards already.');
	await expect(dialog.getByRole('button', { name: 'Create role' })).toBeDisabled();
	await dialog.getByLabel('Role name').fill('auditors');
	await dialog.getByLabel('What it is for (optional)').fill('read every table');
	await pasteSubject(page, dialog, 'Who is in it', GINA, 'Gina Ek');
	await dialog.getByRole('button', { name: 'Add', exact: true }).click();
	await expect(dialog.getByRole('button', { name: 'Leave out Gina Ek' })).toBeVisible();
	await dialog.getByRole('button', { name: 'Create role' }).click();
	await expect(dialog.getByRole('alert')).toContainText('auditors');
	await expect(dialog.getByLabel('Role name')).toBeDisabled();

	await seed(page, { [`PUT ${people}`]: { ...made, assignees: [holder(GINA)] } });
	await dialog.getByRole('button', { name: 'Add the others' }).click();
	await expect(page.getByText('Created role auditors', { exact: true })).toBeVisible();
	await expect(dialog).toHaveCount(0);
	expect(
		(await callsTo(page, '/management/v1/projects/acme/roles'))
			.filter((c) => c.method === 'POST')
			.map((c) => c.body),
	).toEqual([{ name: 'auditors', description: 'read every table' }]);
	expect((await callsTo(page, people)).map((c) => [c.method, c.body])).toEqual([
		['PUT', { user: GINA }],
		['PUT', { user: GINA }],
	]);
});

test('Roles lists, fills, empties and deletes through the role doors, and a role git declares offers nothing', async ({
	page,
}) => {
	await page.goto('/projects/acme/roles');
	await expect(page.getByRole('heading', { level: 1 })).toHaveText('Roles');
	const stewards = page.getByTestId('role-row').filter({ hasText: 'stewards' });
	const platform = page.getByTestId('role-row').filter({ hasText: 'platform' });
	await expect(platform).toContainText('Declared in git');
	await expect(platform.getByRole('button', { name: 'Delete role platform' })).toHaveCount(0);
	await platform.getByRole('button', { name: /^platform/ }).click();
	await expect(platform.getByTestId('assignee')).toContainText('Olle Ås');
	await expect(platform.getByTestId('role-owner')).toContainText('Gina Ek');
	await expect(platform.getByRole('button', { name: /^Describe role/ })).toHaveCount(0);
	await expect(platform.getByRole('button', { name: /^Remove / })).toHaveCount(0);
	await expect(platform.getByRole('form')).toHaveCount(0);

	await stewards.getByRole('button', { name: /^stewards/ }).click();
	await expect(stewards.getByTestId('assignee')).toContainText('Gina Ek');
	await expect(stewards.getByTestId('assignee').getByText('4 Dec 2023')).toHaveAttribute(
		'title',
		'2023-12-04 10:15:00 UTC',
	);
	await expect(stewards.getByTestId('role-owner')).toContainText('since 5 Dec 2023');
	await pasteSubject(page, stewards, 'Principal to add to role stewards', OLLE, 'Olle Ås');
	await stewards.getByRole('button', { name: 'Add', exact: true }).click();
	await expect(stewards).toContainText('Added to role stewards.');
	await stewards.getByRole('button', { name: `Remove ${GINA} from role stewards` }).click();
	const question = page.getByRole('alertdialog');
	await expect(question).toContainText('Remove from role stewards?');
	await expect(question).toContainText('loses every grant made to the role.');
	await question.getByRole('button', { name: 'Remove' }).click();
	await expect(stewards).toContainText('Removed from role stewards.');

	await expect(stewards.getByTestId('role-owner')).toContainText('Olle Ås');
	await pasteSubject(page, stewards, 'Owner to add to role stewards', 'dex~nils');
	await stewards.getByRole('button', { name: 'Add owner' }).click();
	await expect(stewards).toContainText('Added an owner of role stewards.');
	await stewards.getByRole('button', { name: `Remove ${OLLE} as owner of role stewards` }).click();
	await expect(question).toContainText(
		'can no longer add and remove the people in this role as its owner.',
	);
	await question.getByRole('button', { name: 'Remove' }).click();
	await expect(stewards.getByRole('alert')).toHaveText(
		'Removing an owner of role stewards was refused: the catalog keeps this owner',
	);

	await stewards.getByRole('button', { name: 'Describe role stewards' }).click();
	const describe = page.getByRole('dialog', { name: 'Describe role stewards' });
	await expect(describe.getByLabel('Description')).toHaveValue('curate the gold tables');
	await describe.getByLabel('Description').fill('keep the gold tables');
	await describe.getByRole('button', { name: 'Save description' }).click();
	await expect(page.getByTestId('roles-message')).toHaveText(
		'Changed the description of role stewards.',
	);

	await stewards.getByRole('button', { name: 'Delete role stewards' }).click();
	const ending = page.getByRole('alertdialog', { name: 'Delete role stewards' });
	await expect(ending).toContainText('every grant made to it is revoked');
	await expect(ending.getByRole('button', { name: 'Delete role' })).toBeDisabled();
	await ending.getByLabel('Type stewards to confirm').fill('stewards');
	const last = `DELETE /management/v1/projects/acme/roles/${ROLE}`;
	await seed(page, { [last]: { status: 503, body: { detail: 'Service Unavailable' } } });
	await ending.getByRole('button', { name: 'Delete role' }).click();
	await expect(ending.getByRole('alert')).toHaveText(
		'Not confirmed: the catalog failed (HTTP 503). Deleting role stewards may have happened.',
	);
	await seed(page, { [last]: { role: role(ROLE, 'stewards', 'self'), tuples_revoked: 3 } });
	await ending.getByRole('button', { name: 'Delete role' }).click();
	await expect(ending).toHaveCount(0);
	await expect(page.getByTestId('roles-message')).toHaveText(
		'Deleted role stewards (3 grants revoked).',
	);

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
		(await callsTo(page, `/management/v1/projects/acme/roles/${ROLE}/owners`)).map((c) => [
			c.method,
			c.body,
		]),
	).toEqual([
		['PUT', { user: 'dex~nils' }],
		['DELETE', { user: `user:${OLLE}` }],
	]);
	expect(
		(await callsTo(page, `/management/v1/projects/acme/roles/${ROLE}/description`)).map(
			(c) => c.body,
		),
	).toEqual([{ description: 'keep the gold tables' }]);
	expect(
		(await callsTo(page, `/management/v1/projects/acme/roles/${ROLE}`)).filter(
			(c) => c.method === 'DELETE',
		),
	).toHaveLength(2);
});

test('a reader the self-view refuses sees the people and no write control, and fills only a role they own', async ({
	page,
}) => {
	await deny(page, [
		'can_grant_admin',
		'can_grant_member',
		'can_create_role',
		'can_read_assignments',
	]);
	// The catalog tells a plain member the names of people who hold a role, as Gina does.
	await page.request.post(`${MOCK_CATALOG}/__mock/names`, {
		data: { bearer: token, names: { [GINA]: { display_name: 'Gina Ek', email: null } } },
	});
	await page.goto('/projects/acme/members');
	await expect(page.getByTestId('member-row').filter({ hasText: 'Gina Ek' })).toBeVisible();
	await expect(page.getByTestId('member-row').filter({ hasText: 'rask-operator' })).toBeVisible();
	await expect(page.getByRole('button', { name: /^(Make|Remove) / })).toHaveCount(0);
	await expect(page.getByLabel('Member to add')).toHaveCount(0);
	await expect(page.getByTestId('out-of-date')).toHaveCount(0);

	await page.goto('/projects/acme/roles');
	const stewards = page.getByTestId('role-row').filter({ hasText: 'stewards' });
	await stewards.getByRole('button', { name: /^stewards/ }).click();
	await expect(stewards.getByTestId('assignee')).toContainText('Gina Ek');
	await expect(page.getByRole('button', { name: /^(Remove|Delete role) / })).toHaveCount(0);
	await expect(page.getByRole('button', { name: 'New role' })).toHaveCount(0);

	// The self-view answers about the project, which does not know who owns one of its roles.
	await seed(page, {
		[`GET /management/v1/projects/acme/roles/${ROLE}`]: role(ROLE, 'stewards', 'self', {
			assignees: [holder(GINA, '2023-12-04T10:15:00Z')],
			owners: [holder('e2e')],
		}),
	});
	await page.reload();
	await stewards.getByRole('button', { name: /^stewards/ }).click();
	await stewards.getByRole('button', { name: `Remove ${GINA} from role stewards` }).click();
	await page.getByRole('alertdialog').getByRole('button', { name: 'Remove' }).click();
	await expect(stewards).toContainText('Removed from role stewards.');
	// The catalog hides the role from whoever may not give the access that it gives.
	await seed(page, {
		[`PUT /management/v1/projects/acme/roles/${ROLE}/assignees`]: {
			status: 404,
			body: { detail: `role not found: ${ROLE}` },
		},
	});
	// A plain field: the directory answers only someone who may grant.
	await stewards
		.getByRole('textbox', { name: 'Principal to add to role stewards' })
		.fill('dex~nils');
	await stewards.getByRole('button', { name: 'Add', exact: true }).click();
	await expect(stewards.getByRole('alert')).toHaveText(
		'Adding to role stewards was refused: the role is gone, or it gives access that you may not give or take away.',
	);
	await expect(stewards.getByRole('button', { name: /as owner of role|^Add owner/ })).toHaveCount(
		0,
	);
	await expect(page.getByRole('button', { name: /^(Describe role|Delete role)/ })).toHaveCount(0);
});

test('an unanswered self-view offers no write control, says so, and offers them once it is answered', async ({
	page,
}) => {
	const door = 'POST /management/v1/access/my-permissions';
	await seed(page, { [door]: { status: 503, body: { detail: 'openfga down' } } });
	await page.clock.install();
	await page.goto('/projects/acme/members');
	const notice = page.getByTestId('out-of-date');
	await expect(notice).toContainText(
		'Some of your rights could not be read, so actions you are allowed may be missing here.',
	);
	await expect(page.getByTestId('member-row').filter({ hasText: 'Gina Ek' })).toBeVisible();
	await expect(page.getByRole('button', { name: /^(Make|Remove) / })).toHaveCount(0);
	await expect(page.getByLabel('Member to add')).toHaveCount(0);

	const permissions = { can_grant_admin: true, can_grant_member: true };
	await seed(page, { [door]: { results: [{ kind: 'project', id: 'acme', permissions }] } });
	await page.clock.fastForward('00:10');
	await expect(page.getByLabel('Member to add')).toBeVisible();
	await expect(notice).toHaveCount(0);
});

test('where authorization is off, every write control is offered', async ({ page }) => {
	await seed(page, {
		'POST /management/v1/access/my-permissions': { status: 406, body: { detail: 'off' } },
	});
	await page.goto('/projects/acme/members');
	await expect(page.getByLabel('Member to add')).toBeVisible();
	await expect(page.getByTestId('out-of-date')).toHaveCount(0);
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
		// The page uses the whole width except its padding.
		const [column, main] = await Promise.all([
			content.boundingBox(),
			page.locator('#main-content').boundingBox(),
		]);
		expect(column!.width, path).toBeGreaterThan(main!.width - 80);
		// Labels and table heads may be smaller than 13 px, so they are left out.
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
