import { expect, test, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';

// A namespace's page: its tables, its maintenance policy and its grants. The writes must reach the namespace's paths and
// never a table's.

type Body = Record<string, unknown>;

const TABLES = { tables: ['bronze$events', 'gold$catalog', 'gold$metrics'] };

const POLICY = {
	kind: 'namespace',
	id: 'gold',
	set: true,
	compact_enabled: true,
	retention_days: 14,
	retain_versions: 5,
};

const ACL = {
	object: 'namespace:gold',
	grants: [
		{ relation: 'can_read_data', users: ['user:alice'] },
		{ relation: 'can_delete', users: ['user:alice'] },
	],
};

/** What the signed-in person may do. The page shows its actions from this. */
const MY_PERMISSIONS = {
	object: 'namespace:gold',
	subject: 'user:alice',
	// `can_grant_reader` allows a grant of that level alone; `can_revoke_grant` allows a revoke of every level.
	permissions: {
		can_get_metadata: true,
		can_delete: true,
		can_grant_reader: true,
		can_revoke_grant: true,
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
		'GET /management/v1/tables': TABLES,
		'POST /management/v1/namespace/gold/policy/describe': POLICY,
		'POST /management/v1/namespace/gold/policy/set': { ...POLICY, retention_days: 30 },
		'POST /management/v1/namespace/gold/policy/delete': {
			status: 200,
			body: { status: 'deleted', kind: 'namespace', id: 'gold' },
		},
		'POST /management/v1/namespace/gold/access/list': ACL,
		// Without this answer the policy card shows no buttons. The catalog asks `can_delete` for a policy write.
		'POST /management/v1/namespace/gold/access/my-permissions': MY_PERMISSIONS,
		'POST /management/v1/namespace/gold/access/grant': {
			object: 'namespace:gold',
			user: 'user:bob',
			relation: 'reader',
			granted: true,
			changed: true,
		},
	});
});

test('renders the header, table roster, and policy chips from the mocked list + policy', async ({
	page,
}) => {
	await page.goto('/projects/acme/namespaces/gold');
	await expect(page.getByRole('heading', { name: 'gold', exact: true })).toBeVisible();
	await expect(page.getByTestId('namespace-count')).toHaveText('2 tables');
	const main = page.locator('#main-content');
	await expect(main.getByRole('link', { name: 'catalog', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme/tables/gold%24catalog',
	);
	// `events` is a table of `bronze`.
	await expect(main.getByRole('link', { name: 'events', exact: true })).toHaveCount(0);
	await expect(page.getByText('retention 14d', { exact: true })).toBeVisible();
	await expect(page.getByText('keep last 5', { exact: true })).toBeVisible();
});

test('a grant posts the exact {user, relation} body to the NAMESPACE access route', async ({
	page,
}) => {
	await page.goto('/projects/acme/namespaces/gold');
	await page.getByRole('tab', { name: 'access' }).click();
	const effective = page.getByTestId('grants-effective');
	await effective.getByRole('button').first().click();
	await expect(effective.getByRole('table')).toContainText('can_delete');
	// The namespace is in no project the reader can see, so the picker has nobody to offer and is a text field.
	await page.getByRole('textbox', { name: 'Grant to', exact: true }).fill('bob');
	await page.getByLabel('Access level to grant').click();
	await page.getByRole('option', { name: 'reader', exact: true }).click();
	await page.getByRole('button', { name: 'Grant', exact: true }).click();
	await expect(page.getByTestId('grant-result')).toContainText('granted to');
	await expect
		.poll(async () => await callTo(page, '/management/v1/namespace/gold/access/grant'))
		.toMatchObject({ method: 'POST', body: { user: 'bob', relation: 'reader' } });
	expect(await callTo(page, '/management/v1/table/gold/access/grant')).toBeUndefined();
});

test('editing the policy posts the drafted bounds to the namespace policy route', async ({
	page,
}) => {
	await page.goto('/projects/acme/namespaces/gold');
	await page.getByRole('button', { name: 'Edit', exact: true }).click();
	// The page reads the policy again after the write.
	await seed(page, {
		'POST /management/v1/namespace/gold/policy/describe': { ...POLICY, retention_days: 30 },
	});
	await page.getByLabel('retention days').fill('30');
	await page.getByRole('button', { name: 'Save policy' }).click();
	await expect
		.poll(async () => await callTo(page, '/management/v1/namespace/gold/policy/set'))
		.toMatchObject({
			method: 'POST',
			body: { compact_enabled: true, retention_days: 30, retain_versions: 5 },
		});
	// Longer than the default 5 s, because this waits for the write and for the read after it.
	await expect(page.getByText('retention 30d', { exact: true })).toBeVisible({
		timeout: 15_000,
	});
});

test('a person removes a namespace’s policy, and reads whose policy applies then', async ({
	page,
}) => {
	await page.goto('/projects/acme/namespaces/gold');
	await expect(page.getByText('retention 14d', { exact: true })).toBeVisible();
	// Without a policy the catalog answers `set: false`, which is no error.
	await seed(page, {
		'POST /management/v1/namespace/gold/policy/describe': {
			kind: 'namespace',
			id: 'gold',
			set: false,
		},
	});
	await page.getByRole('button', { name: 'Remove', exact: true }).click();
	await expect
		.poll(async () => await callTo(page, '/management/v1/namespace/gold/policy/delete'))
		.toMatchObject({ method: 'POST' });
	await expect(page.getByText(/^No policy here\./)).toBeVisible({
		timeout: 15_000,
	});
});

test('a 403 access review renders the denial state, never the ACL', async ({ page }) => {
	// What the catalog answers someone without `can_delete` on the namespace.
	await seed(page, {
		'POST /management/v1/namespace/gold/access/list': {
			status: 403,
			body: { detail: 'forbidden' },
		},
	});
	await page.goto('/projects/acme/namespaces/gold');
	await page.getByRole('tab', { name: 'access' }).click();
	// The refusal shows while the section is closed.
	await expect(
		page.getByRole('button', {
			name: 'Who can do each action, inherited access included: not visible to you',
		}),
	).toBeVisible();
	await expect(page.locator('#main-content').getByRole('table')).toHaveCount(0);
});

test('a 403 policy write surfaces the owner-rung denial on the card', async ({ page }) => {
	await seed(page, {
		'POST /management/v1/namespace/gold/policy/set': { status: 403, body: { detail: 'forbidden' } },
	});
	await page.goto('/projects/acme/namespaces/gold');
	await page.getByRole('button', { name: 'Edit', exact: true }).click();
	await page.getByRole('button', { name: 'Save policy' }).click();
	await expect(
		page.getByText('Denied: policy changes need modifier access (can_delete).'),
	).toBeVisible();
});

// A grant on one table also lets its holder see every namespace above that table, so such a reader can open this page.
test('a caller who may only SEE the namespace gets no policy actions, and is told which rung is missing', async ({
	page,
}) => {
	await seed(page, {
		'POST /management/v1/namespace/gold/access/my-permissions': {
			object: 'namespace:gold',
			subject: 'user:ivan',
			permissions: { can_get_metadata: true, can_delete: false },
		},
	});
	await page.goto('/projects/acme/namespaces/gold');

	await expect(page.getByRole('heading', { name: 'gold', exact: true })).toBeVisible();
	await expect(
		page.getByRole('paragraph').filter({ hasText: 'Changing this policy needs modifier access' }),
	).toBeVisible({ timeout: 15_000 });
	// `aria-disabled` and not `disabled`, so that each button keeps its tooltip and can take the focus.
	const gated = page.locator('[data-slot="gated-action"]:has([aria-disabled="true"])');
	await expect(gated.filter({ hasText: 'Edit' })).toHaveCount(1);
	await expect(gated.filter({ hasText: 'Remove' })).toHaveCount(1);
	await expect(page.getByRole('button', { name: 'Edit', exact: true })).toHaveAccessibleDescription(
		/^Changing this policy needs modifier access/,
	);
	// `force` passes the CSS that blocks the pointer, so this shows that the click itself is stopped too.
	await page.getByRole('button', { name: 'Edit', exact: true }).click({ force: true });
	await expect(page.getByRole('button', { name: 'Save policy', exact: true })).toHaveCount(0);

	await page.getByRole('tab', { name: 'access' }).click();
	await expect(page.getByTestId('grant-form-none')).toHaveText(
		'You cannot change access on this namespace: granting and revoking here are for its grant managers.',
	);
	await expect(page.getByRole('button', { name: /^(Grant|Revoke)$/ })).toHaveCount(0);
	await expect(page.getByLabel('Access level to grant')).toHaveCount(0);
});

// Some levels let their holder grant access to others, so their labels must say so.
test('the grant picker offers the grant-axis rungs, labelled for what they do', async ({
	page,
}) => {
	await page.goto('/projects/acme/namespaces/gold');
	await page.getByRole('tab', { name: 'access' }).click();
	await page.getByLabel('Access level to grant').click();

	await expect(page.getByRole('option', { name: 'reader', exact: true })).toBeVisible();
	await expect(page.getByRole('option', { name: 'owner', exact: true })).toBeVisible();
	await expect(
		page.getByRole('option', { name: /manage_grants: may grant and revoke any level/ }),
	).toBeVisible();
	await expect(
		page.getByRole('option', { name: /pass_grants: may grant the levels they hold/ }),
	).toBeVisible();
	await expect(
		page.getByRole('option', { name: 'describer: may see it, reads no data', exact: true }),
	).toBeVisible();
	await expect(
		page.getByRole('option', {
			name: 'modifier: may read, write, change and drop it and everything in it, grants nothing',
			exact: true,
		}),
	).toBeVisible();

	// The holder of `classifier` alone cannot see the object, so one entry grants `describer` and then `classifier`.
	await seed(page, {
		'POST /management/v1/namespace/gold/access/my-permissions': {
			...MY_PERMISSIONS,
			permissions: {
				...MY_PERMISSIONS.permissions,
				can_grant_classifier: true,
				can_grant_describer: true,
			},
		},
	});
	await page.reload();
	await page.getByRole('tab', { name: 'access' }).click();
	await page.getByRole('textbox', { name: 'Grant to', exact: true }).fill('bob');
	await page.getByLabel('Access level to grant').click();
	await page
		.getByRole('option', {
			name: 'classifier + describer: may classify columns and see it, reads no data',
			exact: true,
		})
		.click();
	await page.getByRole('button', { name: 'Grant', exact: true }).click();
	await expect(page.getByTestId('grant-result')).toContainText('classifier + describer granted to');
	const grants = (await calls(page)).filter(
		(c) => c.path === '/management/v1/namespace/gold/access/grant',
	);
	expect(grants.map((c) => c.body)).toEqual([
		{ user: 'bob', relation: 'describer' },
		{ user: 'bob', relation: 'classifier' },
	]);
});

// Under centralized granting an owner cannot grant, so the page must say why the controls are missing.
test('a namespace with centralized granting says so, to the owner it constrains', async ({
	page,
}) => {
	await seed(page, {
		'POST /management/v1/namespace/gold/managed-access/describe': {
			object: 'namespace:gold',
			managed_access: true,
		},
	});
	await page.goto('/projects/acme/namespaces/gold');
	await page.getByRole('tab', { name: 'access' }).click();
	await expect(page.getByText(/Granting here is/)).toBeVisible({ timeout: 15_000 });
	await expect(page.getByText(/a grant manager on the warehouse above does that/)).toBeVisible();
});

test('an UNMANAGED namespace stays silent — no policy, no notice', async ({ page }) => {
	await seed(page, {
		'POST /management/v1/namespace/gold/managed-access/describe': {
			object: 'namespace:gold',
			managed_access: false,
		},
	});
	await page.goto('/projects/acme/namespaces/gold');
	await page.getByRole('tab', { name: 'access' }).click();
	await expect(page.getByTestId('access-grants')).toBeVisible({ timeout: 15_000 });
	await expect(page.getByText(/Granting here is/)).toHaveCount(0);
});

test('a dropped namespace shows that it was dropped, with its deadline, and reads none of its governance', async ({
	page,
}) => {
	await seed(page, {
		'POST /v1/namespace/gone/describe': { status: 404, body: { detail: 'namespace not found' } },
		// Dropped twice; the page must name the newer drop.
		'GET /management/v1/namespace/gone/tasks': [
			{
				kind: 'namespace',
				id: 'gone',
				uuid: '0b1f9c2e-0000-4000-8000-000000000001',
				location: 's3://acme-bucket/gone-old',
				dropped_by: 'user:dex~older-dropper',
				dropped_at: '2026-11-10T08:00:00Z',
				expires_at: '2026-11-10T09:00:00Z',
			},
			{
				kind: 'namespace',
				id: 'gone',
				uuid: '5e883388-5ab8-46ff-b835-7d29bf4a72f6',
				location: 's3://acme-bucket/gone',
				dropped_by: 'user:dex~08a8684b-db88-4b73-90a9-3cd1661f5466',
				dropped_at: '2026-11-11T19:31:00Z',
				expires_at: '2026-11-11T20:31:00Z',
			},
		],
	});
	const sent: string[] = [];
	page.on('request', (req) => sent.push(new URL(req.url()).pathname));
	await page.goto('/projects/acme/namespaces/gone');
	const dropped = page.getByTestId('namespace-dropped');
	await expect(dropped).toContainText('This namespace was dropped');
	await expect(dropped).toContainText('dex~08a8684b-db88-4b73-90a9-3cd1661f5466');
	await expect(dropped).not.toContainText('older-dropper');
	await expect(dropped).toContainText(/recoverable until \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC/);
	await expect(page.getByText(/Denied/)).toHaveCount(0);
	expect(sent.filter((p) => /namespace\/gone\/(policy|access|managed-access)/.test(p))).toEqual([]);
});

test('a namespace, table or warehouse the catalog refuses is one the reader cannot see, and its page describes none', async ({
	page,
}) => {
	// The catalog answers 403 for an object that does not exist too, so the page must not say that it exists.
	await seed(page, {
		'POST /v1/namespace/gone/describe': {
			status: 403,
			body: { detail: 'can_get_metadata required on namespace:gone' },
		},
		'POST /v1/table/gone%24t/describe': {
			status: 403,
			body: { detail: 'can_get_metadata required on table:gone$t' },
		},
		'GET /management/v1/warehouses/gone-wh': {
			status: 403,
			body: { detail: 'can_get_metadata required on warehouse:gone-wh' },
		},
		'GET /management/v1/warehouses/never-wh': {
			status: 404,
			body: { detail: 'warehouse not found: never-wh' },
		},
	});
	const sent: string[] = [];
	page.on('request', (req) => sent.push(new URL(req.url()).pathname));
	await page.goto('/projects/acme/namespaces/gone');
	await expect(page.getByTestId('namespace-not-visible')).toContainText(
		'No namespace gone that you can see',
	);
	await expect(page.getByText(/Denied/)).toHaveCount(0);
	await expect(page.getByText(/^\d+ tables?$/)).toHaveCount(0);
	expect(sent.filter((p) => /namespace\/gone\/(policy|access|managed-access)/.test(p))).toEqual([]);

	await page.goto(`/projects/acme/tables/${encodeURIComponent('gone$t')}`);
	await expect(page.getByTestId('table-not-visible')).toContainText(
		'No table gone$t that you can see: it does not exist, or you hold no grant on it.',
	);
	await page.goto('/projects/acme/warehouses/gone-wh');
	await expect(page.getByTestId('warehouse-not-visible')).toContainText(
		'No warehouse gone-wh that you can see: it does not exist, or you hold no grant on it.',
	);
	// The same words for a 404 as for a 403, so that they do not tell whether the warehouse exists.
	await page.goto('/projects/acme/warehouses/never-wh');
	await expect(page.getByTestId('warehouse-not-visible')).toContainText(
		'No warehouse never-wh that you can see: it does not exist, or you hold no grant on it.',
	);
});

test('a page of an object the reader cannot see links only to its ancestors that exist', async ({
	page,
}) => {
	// The project and the warehouse exist; the two namespaces below them do not.
	await seed(page, {
		'GET /management/v1/projects/acme': {
			project: 'acme',
			warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
			admins: [],
		},
		'GET /management/v1/warehouses/acme-wh': {
			id: 'acme-wh',
			project: 'acme',
			bucket: 'acme-bucket',
			root_uri: 's3://acme-bucket',
			status: 'active',
			created_at: '2026-07-01T00:00:00Z',
		},
		'POST /v1/namespace/acme-wh/describe': { properties: {} },
		'POST /v1/namespace/acme-wh%24raw/describe': {
			status: 404,
			body: { detail: 'namespace not found: acme-wh$raw' },
		},
		'POST /v1/namespace/acme-wh%24raw%24gone/describe': {
			status: 404,
			body: { detail: 'namespace not found: acme-wh$raw$gone' },
		},
		'GET /management/v1/projects/nope': { status: 404, body: { detail: 'project not found' } },
		'GET /management/v1/warehouses/lost-wh': {
			status: 404,
			body: { detail: 'warehouse not found: lost-wh' },
		},
	});
	await page.goto('/projects/acme/namespaces/acme-wh%24raw%24gone');
	const next = page.getByRole('navigation', { name: 'Where to go next' });
	await expect(next.getByRole('link', { name: 'acme', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme',
	);
	await expect(next.getByRole('link', { name: 'acme-wh', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme/warehouses/acme-wh',
	);
	await expect(next.getByRole('link')).toHaveCount(2);
	// The breadcrumb shows a level that does not exist as text and links the two that do.
	const trail = page.getByRole('navigation', { name: 'Breadcrumb' });
	await expect(trail.getByRole('link', { name: 'acme-wh', exact: true })).toBeVisible();
	await expect(trail.getByText('raw', { exact: true })).toBeVisible();
	await expect(trail.getByRole('link', { name: 'raw', exact: true })).toHaveCount(0);

	// Here the project does not exist either, so there is nothing to link to.
	await page.goto('/projects/nope/warehouses/lost-wh');
	await expect(page.getByTestId('warehouse-not-visible')).toBeVisible();
	await expect(page.getByRole('navigation', { name: 'Where to go next' })).toHaveCount(0);
});
