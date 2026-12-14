import { expect, test, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';

// Hermetic /namespaces/<id> coverage (sweep group 3): the namespace detail page surfaces the
// catalog's namespace-scoped governance — the table roster (from the same /v1/table list the
// registry groups), the #50 maintenance-policy card (describe/set/delete) and the kind-generalized
// GrantsPanel (list/grant/revoke against the NAMESPACE surface). All of it rides data functions, so
// the wire is seeded on the mock catalog and the writes are asserted through its per-bearer ledger,
// including the one that matters most: the writes land on the NAMESPACE paths, never the table ones.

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

/** The signed-in caller's OWN verdicts — what the page renders its actions from. Distinct from `ACL`
 *  above, which is who-holds-what and is owner-gated; this one describes only the caller. */
const MY_PERMISSIONS = {
	object: 'namespace:gold',
	subject: 'user:alice',
	// `can_grant_reader` and `can_revoke_grant`: GrantForm renders Grant per rung on the caller's own
	// verdict, and Revoke, which takes any rung, offers every rung.
	permissions: {
		can_get_metadata: true,
		can_delete: true,
		can_update_properties: true,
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
		'GET /v1/table': TABLES,
		'POST /management/v1/namespace/gold/policy/describe': POLICY,
		// The write echoes the drafted bounds, exactly as the catalog does.
		'POST /management/v1/namespace/gold/policy/set': { ...POLICY, retention_days: 30 },
		// The ENVELOPE form is mandatory here, not stylistic: this payload carries its own `status`
		// field ("deleted"), which the bare form would read as the HTTP status and answer 500.
		'POST /management/v1/namespace/gold/policy/delete': {
			status: 200,
			body: { status: 'deleted', kind: 'namespace', id: 'gold' },
		},
		'POST /management/v1/namespace/gold/access/list': ACL,
		// The SELF-view. Seeded for every test in this file because the policy card renders FROM it:
		// unseeded it 404s, `perms` stays unanswered, and Edit/Remove/Set policy are correctly absent —
		// which would fail the three specs below as a missing button rather than as the authz story it
		// actually is. `can_delete` is the rung the catalog gates policy writes on, so this is the
		// admin these tests have always been signed in as, now stated on the wire instead of assumed.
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
	// The count comes from the registry list, grouped by the `<namespace>$` prefix.
	await expect(page.getByTestId('namespace-count')).toHaveText('2 tables');
	const main = page.locator('#main-content');
	await expect(main.getByRole('link', { name: 'catalog', exact: true })).toHaveAttribute(
		'href',
		'/projects/acme/tables/gold%24catalog',
	);
	// bronze's table must NOT bleed into gold's roster.
	await expect(main.getByRole('link', { name: 'events', exact: true })).toHaveCount(0);
	// The #50 policy card renders the described policy as chips.
	await expect(page.getByText('retention 14d', { exact: true })).toBeVisible();
	await expect(page.getByText('keep last 5', { exact: true })).toBeVisible();
});

test('a grant posts the exact {user, relation} body to the NAMESPACE access route', async ({
	page,
}) => {
	await page.goto('/projects/acme/namespaces/gold');
	await page.getByRole('tab', { name: 'access' }).click();
	// The actions each principal may take are folded under their own heading: open it to read them.
	const effective = page.getByTestId('grants-effective');
	await effective.getByRole('button').first().click();
	await expect(effective.getByRole('table')).toContainText('can_delete');
	// The object belongs to no project the reader can name, so the picker is a plain field for a key.
	await page.getByRole('textbox', { name: 'Grant to', exact: true }).fill('bob');
	// The manage form's rung picker is the design system's Select (bits-ui) — open by aria-label, click option.
	await page.getByLabel('Access level to grant').click();
	await page.getByRole('option', { name: 'reader', exact: true }).click();
	await page.getByRole('button', { name: 'Grant', exact: true }).click();
	await expect(page.getByTestId('grant-result')).toContainText('granted to');
	// Poll (don't race the ledger) — and pin the PATH so a regression that silently falls back to the
	// table surface can't pass.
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
	// The write refreshes the describe read in the same flight, so the card re-renders from the
	// catalog's POST-write state, never from a local splice. Model that here: a real catalog would
	// describe the policy it just stored.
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
	// The card re-renders from the server's post-write state — latest bounds, no stale chips. A longer
	// budget than the 5s default: this render now waits on the write AND the describe it refreshes,
	// two round trips on an origin the whole suite shares.
	await expect(page.getByText('retention 30d', { exact: true })).toBeVisible({
		timeout: 15_000,
	});
});

test('removing the policy deletes it and the card falls back to the global-defaults state', async ({
	page,
}) => {
	await page.goto('/projects/acme/namespaces/gold');
	await expect(page.getByText('retention 14d', { exact: true })).toBeVisible();
	// Same single-flight refresh: after the delete the catalog answers that no policy is set
	// (`set: false`), which is the honest "global defaults apply" state — not an error.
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
	// Same two-round-trip budget as the set case above.
	await expect(page.getByText('No policy — the sweep applies the global defaults.')).toBeVisible({
		timeout: 15_000,
	});
});

test('a 403 access review renders the denial state, never the ACL', async ({ page }) => {
	// Re-seeding the same key wins — deny the review like the catalog's FGA gate (owner-rung
	// can_delete on the namespace) does for a non-owner.
	await seed(page, {
		'POST /management/v1/namespace/gold/access/list': {
			status: 403,
			body: { detail: 'forbidden' },
		},
	});
	await page.goto('/projects/acme/namespaces/gold');
	await page.getByRole('tab', { name: 'access' }).click();
	// The refusal is said in the closed section's summary line, so the closed section never hides it.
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

// UPWARD VISIBILITY made this page reachable by someone who cannot act on it: a grant on ONE table
// now lights `can_get_metadata` on every namespace above it, so a reader legitimately lands here.
// Before the self-view the page rendered Edit / Remove / Set policy to that person unconditionally
// and only reported the denial after the click — a button whose sole purpose was to fail.
test('a caller who may only SEE the namespace gets no policy actions, and is told which rung is missing', async ({
	page,
}) => {
	await seed(page, {
		// The single-table grantee: visible, and nothing more. `can_delete` false is the whole test.
		'POST /management/v1/namespace/gold/access/my-permissions': {
			object: 'namespace:gold',
			subject: 'user:ivan',
			permissions: { can_get_metadata: true, can_delete: false, can_update_properties: false },
		},
	});
	await page.goto('/projects/acme/namespaces/gold');

	// The page still RENDERS — visibility is the point of the child edge.
	await expect(page.getByRole('heading', { name: 'gold', exact: true })).toBeVisible();
	// …and it names the missing rung rather than going silent, which would read as a broken page.
	await expect(
		page.getByRole('paragraph').filter({ hasText: 'Changing this policy needs modifier access' }),
	).toBeVisible({ timeout: 15_000 });
	// The policy's actions are VISIBLE and REFUSED, not absent (#143): a namespace that holds a policy
	// offers Edit and Remove, each wrapped in GatedAction, which marks the control `aria-disabled`, not
	// `disabled`, so it keeps its tooltip and its place in the tab order.
	const gated = page.locator('[data-slot="gated-action"]:has([aria-disabled="true"])');
	await expect(gated.filter({ hasText: 'Edit' })).toHaveCount(1);
	await expect(gated.filter({ hasText: 'Remove' })).toHaveCount(1);
	// The reason is each refused control's description, so a screen reader hears why on the button.
	await expect(page.getByRole('button', { name: 'Edit', exact: true })).toHaveAccessibleDescription(
		/^Changing this policy needs modifier access/,
	);
	// …and genuinely inert: the capture-phase guard swallows the click, so the edit form must not open.
	// Forced past the pointer-events styling to prove the guard rather than the CSS.
	await page.getByRole('button', { name: 'Edit', exact: true }).click({ force: true });
	await expect(page.getByRole('button', { name: 'Save policy', exact: true })).toHaveCount(0);

	// Its access form renders no grant or revoke it may not use, and says so in one line (FE-025).
	await page.getByRole('tab', { name: 'access' }).click();
	await expect(page.getByTestId('grant-form-none')).toHaveText(
		'You cannot change access on this namespace: granting and revoking here are for its grant managers.',
	);
	await expect(page.getByRole('button', { name: /^(Grant|Revoke)$/ })).toHaveCount(0);
	await expect(page.getByLabel('Access level to grant')).toHaveCount(0);
});

// The GRANT AXIS. Granting used to be a side-effect of `owner`, so the picker offered four data
// rungs and nothing else — there was no way to say "administer access but read nothing". These two
// are the axis, and they carry explanatory labels because picking the wrong one hands out the
// authority to hand out authority.
test('the grant picker offers the grant-axis rungs, labelled for what they do', async ({
	page,
}) => {
	await page.goto('/projects/acme/namespaces/gold');
	await page.getByRole('tab', { name: 'access' }).click();
	await page.getByLabel('Access level to grant').click();

	// The four data rungs keep their bare names — `reader` means what it says.
	await expect(page.getByRole('option', { name: 'reader', exact: true })).toBeVisible();
	await expect(page.getByRole('option', { name: 'owner', exact: true })).toBeVisible();
	// The grant axis does not, so it is spelled out in the option itself.
	await expect(
		page.getByRole('option', { name: /manage_grants — may grant anything/ }),
	).toBeVisible();
	await expect(
		page.getByRole('option', { name: /pass_grants — may re-grant what they hold/ }),
	).toBeVisible();
	// The two levels either side of the data rungs say what they allow, as the grant axis does.
	await expect(
		page.getByRole('option', { name: 'describer — may see it, reads no data', exact: true }),
	).toBeVisible();
	await expect(
		page.getByRole('option', {
			name: 'modifier — may change and retire it, grants nothing',
			exact: true,
		}),
	).toBeVisible();

	// A steward: `classifier` alone does not see the object, so the picker offers it with `describer`
	// as ONE entry, and granting it sends both rungs, `describer` first.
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
	// The object belongs to no project the reader can name, so the picker is a plain field for a key.
	await page.getByRole('textbox', { name: 'Grant to', exact: true }).fill('bob');
	await page.getByLabel('Access level to grant').click();
	await page
		.getByRole('option', {
			name: 'classifier + describer — may label it and see it, reads no data',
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

// MANAGED ACCESS (C4). The flag is the REASON an owner's grant controls are absent, so the page has
// to say so — an unexplained absence is indistinguishable from a bug, and the person best placed to
// misread it is the owner who expected to be able to grant.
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
		// Dropped twice: the newer drop is the one the page names.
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
	// A top-level namespace dropped with no grace period leaves no trash record, and its describe is
	// refused (403) for a caller who can see no ancestor of it. A 403 is the catalog keeping existence
	// to itself, so no page says "you lack access" as though the object were there.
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
	// Its header counts no tables: a count would describe the namespace it just said it cannot show.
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
	// A 404 reads as the 403 does, so the page never tells a missing warehouse from a hidden one.
	await page.goto('/projects/acme/warehouses/never-wh');
	await expect(page.getByTestId('warehouse-not-visible')).toContainText(
		'No warehouse never-wh that you can see: it does not exist, or you hold no grant on it.',
	);
});

test('a page of an object the reader cannot see links only to its ancestors that exist', async ({
	page,
}) => {
	// The project and the warehouse are there; the namespace between them and the missing one is not.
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
	// The namespace between them does not exist for this reader, so it is not offered.
	await expect(next.getByRole('link')).toHaveCount(2);
	// Nor does the breadcrumb send the reader there: it names the level, as text, and links the two that exist.
	const trail = page.getByRole('navigation', { name: 'Breadcrumb' });
	await expect(trail.getByRole('link', { name: 'acme-wh', exact: true })).toBeVisible();
	await expect(trail.getByText('raw', { exact: true })).toBeVisible();
	await expect(trail.getByRole('link', { name: 'raw', exact: true })).toHaveCount(0);

	// A warehouse whose project is not there either has nowhere to send the reader.
	await page.goto('/projects/nope/warehouses/lost-wh');
	await expect(page.getByTestId('warehouse-not-visible')).toBeVisible();
	await expect(page.getByRole('navigation', { name: 'Where to go next' })).toHaveCount(0);
});
