import { expect, test, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { pasteSubject } from '../principal-field';
import { tableStats } from '../table-stats';

// A table's Access tab: the grants on the table and on everything that contains it, who can do each action, and why a
// person or role may do it.

// Each moment is printed with the browser's offset.
test.use({ timezoneId: 'UTC' });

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

/** The reads of a table's page. Without `describe` it shows nothing. */
const DETAIL_ROUTES = {
	[`POST /v1/table/${TABLE}/describe`]: {
		version: 1,
		location: `s3://acme-bucket/${TABLE_ID}`,
		schema: { fields: [{ name: 'id', type: { type: 'int64' }, nullable: false }] },
	},
	[`POST /v1/table/${TABLE}/stats`]: tableStats(1, 10),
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
		// This answer includes inherited access: Dana's grant is on the namespace.
		[`POST /management/v1/table/${TABLE}/access/list`]: {
			object: TABLE_OBJ,
			name: TABLE_ID,
			grants: [
				{ relation: 'can_read_data', users: ['user:dex~alice', 'user:dex~dana'] },
				{ relation: 'can_write_data', users: [] },
			],
		},
		[`POST /management/v1/namespace/${GOLD}/access/graph`]: {
			status: 403,
			body: { detail: 'forbidden' },
		},
		'POST /management/v1/warehouse/acme-wh/access/graph': {
			object: 'warehouse:acme-wh',
			nodes: [
				{ id: 'warehouse:acme-wh', type: 'warehouse', label: 'acme-wh' },
				{ id: 'user:dex~wendy', type: 'user', label: 'dex~wendy' },
				{ id: 'project:acme', type: 'project', label: 'acme' },
			],
			edges: [
				{ source: 'user:dex~wendy', target: 'warehouse:acme-wh', relation: 'manage_grants' },
				// OpenFGA holds the `:` of a key percent-encoded.
				{
					source: 'user:kubernetes~system%3Aserviceaccount%3Adefault%3Arask-sa-maintenance',
					target: 'warehouse:acme-wh',
					relation: 'maintenance',
				},
				// Not a grant: it links the warehouse to a namespace inside it.
				{ source: 'namespace:5e1f0c2a', target: 'warehouse:acme-wh', relation: 'child' },
				{ source: 'warehouse:acme-wh', target: 'project:acme', relation: 'project' },
			],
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
			grants: [{ relation: 'can_read_assignments', users: ['user:dex~wendy'] }],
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
			assignees: [{ user: 'user:dex~carol', since: '2026-12-02T10:15:00Z' }],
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
				{ id: 'user:dex~alice', type: 'user', label: 'dex~alice' },
				{ id: ROLE_SUBJECT, type: 'role', label: `${ROLE}#assignee` },
				{ id: SUB_OBJ, type: 'namespace', label: SUB_OBJ.slice(10) },
			],
			edges: [
				{
					source: 'user:dex~alice',
					target: TABLE_OBJ,
					relation: 'owner',
					since: '2026-12-03T10:15:00Z',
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
				{ id: 'user:dex~dana', type: 'user', label: 'dex~dana' },
				{ id: GOLD_OBJ, type: 'namespace', label: GOLD_OBJ.slice(10) },
			],
			edges: [
				{
					source: 'user:dex~dana',
					target: SUB_OBJ,
					relation: 'reader',
					expires_at: '2099-01-02T03:04:05Z',
				},
				{ source: SUB_OBJ, target: GOLD_OBJ, relation: 'parent' },
			],
		},
	});
});

test('the Access tab lists each grant once, at the level it is held, and a refused level in words', async ({
	page,
}) => {
	await page.goto(`/projects/acme/tables/${TABLE}?tab=access`);
	const held = page.getByTestId('grants-held');
	const heldBy = (who: string) => held.getByRole('row').filter({ hasText: who });
	await expect(heldBy('dex~alice')).toContainText('owner');
	await expect(heldBy('dex~alice')).toContainText('this table');
	await expect(held.getByRole('columnheader')).toContainText([
		'who',
		'access level',
		'held on',
		'since',
	]);
	await expect(
		heldBy('dex~alice').getByRole('cell', { name: '2026-12-03', exact: true }).locator('time'),
	).toHaveAttribute('title', '2026-12-03 10:15:00 UTC');
	// The catalog gave no time for this one.
	await expect(heldBy('dex~wendy').locator('time')).toHaveCount(0);
	await expect(heldBy('role stewards').filter({ hasText: 'this table' })).toContainText('reader');
	// Dana's grant is on the namespace, so it must not be listed for the table as well.
	await expect(heldBy('dex~dana')).toHaveCount(1);
	await expect(heldBy('dex~dana')).toContainText('reader');
	await expect(heldBy('dex~dana')).not.toContainText('this table');
	await expect(heldBy('dex~dana')).toContainText('until 2099-01-02 03:04:05 UTC');
	await expect(heldBy('dex~dana').getByRole('link')).toHaveText('namespace acme-wh › gold › sub');
	await expect(heldBy('dex~dana').getByRole('link')).toHaveAttribute(
		'href',
		`/projects/acme/namespaces/${SUB}`,
	);
	await expect(heldBy('dex~wendy')).toContainText('manage_grants');
	await expect(
		heldBy('dex~wendy').getByRole('link', { name: 'warehouse acme-wh' }),
	).toHaveAttribute('href', '/projects/acme/warehouses/acme-wh');
	await expect(heldBy('role stewards').getByRole('link', { name: 'project acme' })).toHaveAttribute(
		'href',
		'/projects/acme',
	);
	const account = heldBy('rask-sa-maintenance');
	await expect(account).toContainText('maintenance');
	await expect(
		account.getByRole('button', {
			name: 'Copy kubernetes~system:serviceaccount:default:rask-sa-maintenance',
		}),
	).toBeVisible();
	// These tuples are not grants.
	for (const structural of ['parent', 'child', 'admin_revision', 'namespace:5e1f0c2a']) {
		await expect(held.getByRole('row').filter({ hasText: structural })).toHaveCount(0);
	}
	await expect(held).toContainText('Grants held on namespace acme-wh › gold: not visible to you.');

	const effective = page.getByTestId('grants-effective');
	const summary = effective.getByRole('button', {
		name: 'Who can do each action, inherited access included (1 action)',
	});
	await expect(summary).toHaveAttribute('aria-expanded', 'false');
	await expect(effective.getByRole('row')).toHaveCount(0);
	await summary.focus();
	await page.keyboard.press('Enter');
	await expect(summary).toHaveAttribute('aria-expanded', 'true');
	await expect(effective).toContainText('including access inherited');
	await expect(effective.getByRole('row').filter({ hasText: 'can_read_data' })).toContainText(
		'dex~dana',
	);
	await expect(effective.getByRole('row').filter({ hasText: 'can_write_data' })).toHaveCount(0);
	expect(await calls(page, `/management/v1/namespace/${SUB}/access/list`)).toHaveLength(0);
});

test('a warehouse lists the grants on what is in it, and a grant on a dropped table can be revoked there', async ({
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
	await page.goto('/projects/acme/warehouses/acme-wh');
	const within = page.getByTestId('grants-within');
	const rowOf = (who: string) => within.getByRole('row').filter({ hasText: who });
	await expect(rowOf('dex~alice')).toContainText('ended 2020-01-02 03:04:05 UTC');
	await expect(rowOf('dex~alice').getByRole('link')).toHaveText('table acme-wh › gold › sub › t');
	await expect(
		rowOf('dex~alice').getByRole('cell', { name: '2020-01-01', exact: true }),
	).toBeVisible();
	await expect(rowOf('dex~alice').getByRole('button', { name: /^Revoke/ })).toHaveCount(0);

	await within.getByRole('button', { name: 'Show more grants' }).click();
	await expect(rowOf('dex~erin')).toContainText(
		'dropped can be restored until 2099-02-03 04:05:06 UTC',
	);
	await expect(rowOf('dex~wendy')).toHaveCount(0);
	await expect(within).toContainText('restoring it brings back all but the ones you revoke here');
	await expect(rowOf('dex~frank')).toContainText('could be restored until 2020-02-03 04:05:06 UTC');
	const confirm = (name: string) =>
		page.getByRole('alertdialog', { name }).getByRole('button', { name: 'Revoke' }).click();
	await rowOf('dex~frank')
		.getByRole('button', { name: /^Revoke/ })
		.click();
	await expect(page.getByRole('alertdialog')).toContainText(
		'loses this grant for good: restoring the table does not bring it back.',
	);
	await confirm('Revoke writer on dropped table acme-wh › gold › older?');
	await expect(within.getByRole('alert')).toContainText(
		'was not revoked: you may not revoke access on it, or it is no longer there.',
	);
	await seed(page, { [nextPage]: { grants: [lapsed, own], page_token: null } });
	await rowOf('dex~erin')
		.getByRole('button', {
			name: 'Revoke writer on dropped table acme-wh › gold › old from dex~erin',
		})
		.click();
	await confirm('Revoke writer on dropped table acme-wh › gold › old?');
	await expect(rowOf('dex~erin')).toHaveCount(0);
	expect((await calls(page, `${revoke}?uuid=${uuid}`))[0]?.body).toEqual({
		user: 'dex~erin',
		relation: 'writer',
	});
});

test('each grant held is one row whose who, access level and place line up, at a desktop and a phone width', async ({
	page,
}) => {
	for (const viewport of [
		{ width: 1440, height: 900 },
		{ width: 390, height: 844 },
	]) {
		await page.setViewportSize(viewport);
		await page.goto(`/projects/acme/tables/${TABLE}?tab=access`);
		const held = page.getByTestId('grants-held');
		await expect(held.getByRole('row').filter({ hasText: 'rask-sa-maintenance' })).toHaveCount(1);
		// The cells of a row start on the same line and lie inside the row, and the row lies inside the panel.
		const misaligned = await held.evaluate((panel) => {
			const edge = panel.getBoundingClientRect();
			// The position of the first text, which can differ from that of the box around it.
			const firstLineTop = (el: Element): number => {
				const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
				for (let text = walker.nextNode(); text !== null; text = walker.nextNode()) {
					if (!text.textContent?.trim()) continue;
					const range = document.createRange();
					range.selectNodeContents(text);
					return range.getClientRects()[0]?.top ?? Number.NaN;
				}
				return Number.NaN;
			};
			return [...panel.querySelectorAll('tbody tr')].flatMap((row) => {
				const box = row.getBoundingClientRect();
				// Who, access level, held on.
				const texts = [row.children[0] ?? null, row.children[1] ?? null, row.children[2] ?? null];
				if (texts.some((t) => t === null)) return [`${row.textContent}: a cell is missing`];
				const tops = texts.map((t) => firstLineTop(t!));
				// A phone shows no `since` column, and a cell that is not shown has no box.
				const cells = [...row.children]
					.map((c) => c.getBoundingClientRect())
					.filter((c) => c.width > 0);
				const out = cells.some(
					(c) =>
						c.top < box.top - 1 ||
						c.bottom > box.bottom + 1 ||
						c.left < edge.left - 1 ||
						c.right > edge.right + 1,
				);
				return Math.max(...tops) - Math.min(...tops) > 2 || out
					? [`${row.textContent}: tops ${tops.join(', ')}${out ? ', outside its row' : ''}`]
					: [];
			});
		});
		expect(misaligned, `at ${viewport.width}px`).toEqual([]);
	}
});

test('why: a role picked from the project is checked, and the graph opens one hop at a time', async ({
	page,
}) => {
	// A finished read is reused for 1 s. The clock stands still so that a slow test does not pass that second.
	await page.clock.setFixedTime(new Date('2026-12-01T10:00:00Z'));
	await page.goto(`/projects/acme/tables/${TABLE}?tab=access`);
	const grants = page.getByTestId('access-grants');
	await grants.getByRole('combobox', { name: 'Check for' }).click();
	await expect(page.getByRole('option')).toHaveText([
		'role stewards',
		'user:dex~bob · member, admin',
	]);
	// The typed text is offered too, so that somebody outside the project can be entered.
	await page.getByLabel('Check for: search').fill('stew');
	await expect(page.getByRole('option')).toHaveText(['role stewards', 'Use stew']);
	await page.getByRole('option', { name: 'role stewards' }).click();
	await expect(grants.getByRole('combobox', { name: 'Check for' })).toHaveText('role stewards');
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
	// The namespace's own grants are drawn only on request.
	await expect(graph).toContainText('acme-wh › gold › sub');
	await expect(graph).not.toContainText('dex~dana');

	await graph
		.getByRole('button', { name: 'Show the grants on namespace acme-wh › gold › sub' })
		.click();
	await expect(graph).toContainText('dex~dana');
	// The graph uses the read that the table of grants already made.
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
				{ id: 'user:dex~wendy', type: 'user', label: 'dex~wendy' },
				{ id: 'project:acme', type: 'project', label: 'acme' },
			],
			edges: [
				{ source: 'user:dex~wendy', target: 'warehouse:acme-wh', relation: 'manage_grants' },
				{ source: 'warehouse:acme-wh', target: 'project:acme', relation: 'project' },
			],
		},
	});
	await page.goto('/projects/acme/warehouses/acme-wh');
	const grants = page.getByTestId('access-grants');
	await expect(grants.getByRole('row').filter({ hasText: 'this warehouse' })).toContainText(
		'dex~wendy',
	);
	await expect(grants).toContainText(
		'Project acme does not list its members: not visible to you; its roles: not visible to you. Paste an id for anyone else.',
	);
	await pasteSubject(page, grants, 'Check for', 'dex~svc');
	await grants.getByLabel('Action to check').click();
	await page.getByRole('option', { name: 'can_read_assignments' }).click();
	await grants.getByRole('button', { name: 'Check', exact: true }).click();
	await expect(grants.getByTestId('access-verdict')).toContainText(
		'dex~svc cannot can_read_assignments on this warehouse.',
	);
	expect((await calls(page, '/management/v1/warehouse/acme-wh/access/check'))[0]?.body).toEqual({
		user: 'dex~svc',
		relation: 'can_read_assignments',
	});
	await expect(grants.getByTestId('access-graph')).toContainText('acme');
});
