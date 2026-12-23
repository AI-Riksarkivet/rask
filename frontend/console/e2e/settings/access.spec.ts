import { expect, test } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { seed as seedFor } from '../mock-client';
import { MOCK_CATALOG } from '../ports';
import { TABLE } from './access-fixtures';

// The Users & roles page, against the mock catalog. The mock records the access requests of each bearer and answers them
// at `/__mock/access`. The tests run in parallel against one mock, so each signs in with a bearer of its own.

type Body = Record<string, unknown>;
type AccessState = {
	extraTuples: Body[];
	written: Body[];
	deleted: Body[];
	expandBody: Body | null;
	listUsersBodies: Body[];
	listObjectsBody: Body | null;
	simulateBodies: Body[];
	/** How often the page has read `/management/v1/events`. */
	eventProbes: number;
};

let token: string;

test.use({ timezoneId: 'UTC' });

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await seedFor(page, token, { 'GET /management/v1/me': ME_ADMIN });
});

const accessState = async (page: import('@playwright/test').Page): Promise<AccessState> => {
	const res = await page.request.get(`${MOCK_CATALOG}/__mock/access`, {
		headers: { authorization: `Bearer ${token}` },
	});
	return (await res.json()) as AccessState;
};

const open = async (page: import('@playwright/test').Page) => {
	await page.goto('/settings/access');
	// 20 s, because this page loads Svelte Flow, the largest chunk.
	await expect(page.getByRole('heading', { name: 'Users & roles', level: 1 })).toBeVisible({
		timeout: 20_000,
	});
};

/** Clicks until the button is pressed. The page can be visible before its listeners are attached, and a click then does
 *  nothing. */
const pressView = async (page: import('@playwright/test').Page, label: string) => {
	const button = page.getByRole('button', { name: label });
	await expect(async () => {
		await button.click();
		await expect(button).toHaveAttribute('aria-pressed', 'true', { timeout: 1000 });
	}).toPass({ timeout: 20_000 });
};

const ask = async (
	page: import('@playwright/test').Page,
	shape: 'What can…' | 'Who can…' | 'Why…',
	fields: Partial<Record<'Subject' | 'Permission' | 'Object' | 'Object type', string>>,
) => {
	await page.getByRole('button', { name: shape }).click();
	for (const [label, value] of Object.entries(fields)) {
		await page.getByLabel(label, { exact: true }).fill(value);
	}
	await page.getByRole('button', { name: 'Run' }).click();
};

test('the graph opens on the reader with their first hop, and each node opens its own', async ({
	page,
}) => {
	const reads: URLSearchParams[] = [];
	page.on('request', (req) => {
		const url = new URL(req.url());
		if (url.pathname.endsWith('/management/v1/access/tuples') && req.method() === 'GET')
			reads.push(url.searchParams);
	});
	await open(page);
	await expect(page.getByTestId('graph-start')).toHaveText('user:alice');
	const nodes = page.locator('[data-slot="access-node"]');
	// The graph starts at the reader, alice. She owns the table, so it is drawn; bob is not connected to her directly.
	await expect(nodes.filter({ hasText: 'db1$t' }).first()).toBeVisible();
	await expect(nodes.filter({ hasText: 'bob' })).toHaveCount(0);
	// A person's own node holds no grant, and says where theirs are.
	await nodes.filter({ hasText: 'alice' }).first().click();
	const inspector = page.getByRole('complementary').filter({ hasText: 'Tuples' });
	await expect(inspector).toContainText(
		'What this person is granted is stored on each object it opens, and the graph draws it.',
	);
	await expect(inspector).not.toContainText('No tuples stored');
	await expect(inspector.getByRole('button', { name: 'Grant' })).toHaveCount(0);
	await nodes.filter({ hasText: 'db1$t' }).first().click();
	await expect(nodes.filter({ hasText: 'bob' }).first()).toBeVisible();
	// The table's namespace is a tuple on it too, and no grant: deleting it would cut the table off from every grant above.
	await expect(inspector.getByRole('listitem').filter({ hasText: 'parent' })).toBeVisible();
	await expect(inspector.getByRole('button', { name: /^Revoke user:/ })).toHaveCount(3);
	await expect(inspector.getByRole('button', { name: /^Revoke / })).toHaveCount(3);
	// Every read names a node; none asks for the whole store.
	expect(reads.length).toBeGreaterThan(0);
	for (const q of reads) expect(q.has('object') || q.has('user')).toBe(true);

	// The graph starts at the table's uuid object: the catalog resolves a name given as `object`, but not as `user`.
	await page.getByLabel('A person, role or object to start from').fill('table:db1$t');
	await page.getByRole('button', { name: 'Start here' }).click();
	await expect(page).toHaveURL(new RegExp(`from=${encodeURIComponent(TABLE)}`));
});

test('"why" answers yes or no and draws how the access comes about, hop by hop', async ({
	page,
}) => {
	await open(page);
	await expect(page.getByRole('button', { name: 'table:db1$t', exact: true })).toHaveAttribute(
		'title',
		TABLE,
	);
	await ask(page, 'Why…', {
		Subject: 'user:alice',
		Permission: 'can_read_data',
		Object: 'table:db1$t',
	});

	await expect(page.getByText('ALLOWED')).toBeVisible();
	// The inspector shows the uuid object that the catalog resolved the name to.
	await expect(page.getByText(TABLE, { exact: true })).toBeVisible();
	await expect(page.getByTitle('db1$t', { exact: true })).toBeVisible();
	await expect(
		page.locator('[data-slot="access-node"]').filter({ hasText: 'db1$t' }).first(),
	).toBeVisible();
	// The derivation follows `owner from parent` into `namespace:db1`, which needs a depth of more than one.
	await expect(page.getByRole('heading', { name: 'Derivation' })).toBeVisible();
	await expect(page.getByText('inherited from').first()).toBeVisible();

	expect((await accessState(page)).expandBody).toMatchObject({
		object: 'table:db1$t',
		relation: 'can_read_data',
		depth: 3,
	});
});

test('"who can" lists everyone who holds an access level, through a role included', async ({
	page,
}) => {
	await open(page);
	await ask(page, 'Who can…', { Permission: 'reader', Object: 'table:db1$t' });

	await expect(page.getByText('2 subject(s) hold reader')).toBeVisible();
	// Each person is one node, though the list and the stored grants both name them.
	for (const person of ['alice', 'bob'])
		await expect(page.locator('[data-slot="access-node"]').filter({ hasText: person })).toHaveCount(
			1,
		);
	expect((await accessState(page)).listUsersBodies[0]).toMatchObject({
		object: 'table:db1$t',
		relation: 'reader',
	});
});

test('a list the store cut short says there may be more, never that there is', async ({ page }) => {
	await seedFor(page, token, {
		'POST /management/v1/access/list-users': {
			users: ['user:alice'],
			object: TABLE,
			name: 'db1$t',
			relation: 'reader',
			user_type: 'user',
			user_relation: null,
			truncated: true,
		},
		'POST /management/v1/access/list-objects': {
			objects: [TABLE],
			names: { [TABLE]: 'db1$t' },
			user: 'user:alice',
			relation: 'can_read_data',
			type: 'table',
			truncated: true,
		},
	});
	await open(page);
	await ask(page, 'Who can…', { Permission: 'reader', Object: 'table:db1$t' });
	await expect(page.getByText(/1 subject\(s\) hold reader .*there may be more$/)).toBeVisible();
	await ask(page, 'What can…', {
		Subject: 'user:alice',
		Permission: 'can_read_data',
		'Object type': 'table',
	});
	await expect(page.getByText(/on 1 table object\(s\)\..*there may be more$/)).toBeVisible();

	await ask(page, 'Why…', {
		Subject: 'user:alice',
		Permission: 'can_read_data',
		Object: 'table:db1$t',
	});
	await page.getByRole('button', { name: /^Revoke user:alice owner/ }).click();
	await expect(page.getByRole('alertdialog')).toContainText(
		'The list may be incomplete, so there may be more.',
	);
});

test('"what can" lists the objects a person may act on', async ({ page }) => {
	await open(page);
	await ask(page, 'What can…', {
		Subject: 'user:alice',
		Permission: 'can_read_data',
		'Object type': 'table',
	});

	await expect(page.getByText('holds can_read_data on 2 table object(s)')).toBeVisible();
	expect((await accessState(page)).listObjectsBody).toMatchObject({
		user: 'user:alice',
		relation: 'can_read_data',
		type: 'table',
	});
});

test('the filters narrow what is drawn, with no new read', async ({ page }) => {
	await open(page);
	await ask(page, 'Who can…', { Permission: 'reader', Object: 'table:db1$t' });
	await expect(page.getByText('2 subject(s) hold reader')).toBeVisible();

	// The grants stored on the table are drawn a moment after the answer, and add nodes.
	await expect(
		page.locator('[data-slot="access-node"]').filter({ hasText: 'contractor' }),
	).toBeVisible();

	const before = (await accessState(page)).listUsersBodies.length;
	const nodesBefore = await page.locator('[data-slot="access-node"]').count();

	await page.getByRole('button', { name: 'Filter' }).click();
	await page.getByLabel('Filter by type user').click();
	await expect(page.getByRole('button', { name: 'Clear filters' })).toBeVisible();
	await expect
		.poll(async () => page.locator('[data-slot="access-node"]').count())
		.toBeLessThan(nodesBefore);

	// Filtering sends no request.
	expect((await accessState(page)).listUsersBodies.length).toBe(before);
});

test('query, seed and facets live in the URL, so the view is a link', async ({ page }) => {
	await open(page);
	await ask(page, 'Why…', {
		Subject: 'user:alice',
		Permission: 'can_read_data',
		Object: 'table:db1$t',
	});
	await expect(page.getByText('ALLOWED')).toBeVisible();

	// The address can change after the verdict is shown, so wait for it.
	await expect(page).toHaveURL((u) => u.searchParams.get('q') === 'why');
	const url = new URL(page.url());
	expect(url.searchParams.get('user')).toBe('user:alice');
	expect(url.searchParams.get('relation')).toBe('can_read_data');
	expect(url.searchParams.get('object')).toBe('table:db1$t');
	expect(url.searchParams.get('_w')).toBeNull();

	// Opening the address gives the same answer.
	await page.goto(url.toString());
	await expect(page.getByText('ALLOWED')).toBeVisible();
	await expect(page.getByRole('heading', { name: 'Derivation' })).toBeVisible();
});

for (const refused of [false, true]) {
	test(
		refused
			? 'a refused revoke says the catalog’s reason, and a bookkeeping tuple offers no revoke'
			: 'a revoke says how many people hold the access before it removes anything',
		async ({ page }) => {
			// A tuple of the catalog's own, which it refuses to delete.
			await page.request.post(`${MOCK_CATALOG}/__mock/access/tuple`, {
				data: {
					bearer: token,
					tuple: { user: 'tuple_migration:m1', relation: 'tuple_migration', object: 'table:db1$t' },
				},
			});
			if (refused) {
				await page.request.post(`${MOCK_CATALOG}/__mock/access/config`, {
					data: { bearer: token, failWrites: true },
				});
			}
			await open(page);
			await ask(page, 'Why…', {
				Subject: 'user:alice',
				Permission: 'can_read_data',
				Object: 'table:db1$t',
			});
			await expect(page.getByText('ALLOWED')).toBeVisible();

			// It is listed without a revoke button; alice's grant has one.
			const bookkeeping = page
				.locator('aside li')
				.filter({ has: page.getByText('tuple_migration', { exact: true }) });
			await expect(bookkeeping).toHaveCount(1);
			await expect(bookkeeping.getByRole('button', { name: /^Revoke / })).toHaveCount(0);

			await page.getByRole('button', { name: /^Revoke user:alice owner/ }).click();

			// The question names the person and the object, says what stays, and counts who holds the relation.
			const question = page.getByRole('alertdialog', { name: 'Revoke owner on table db1 › t?' });
			await expect(question).toContainText('alice loses what this grant gives.');
			await expect(question).toContainText('a role or a level above gives them stays');
			await expect(question.getByText(/principals? currently hold/)).toBeVisible();
			const measured = await accessState(page);
			expect(measured.listUsersBodies.at(-1)).toMatchObject({
				object: TABLE,
				relation: 'owner',
			});
			expect(measured.deleted).toHaveLength(0);

			await page.getByRole('button', { name: 'Revoke', exact: true }).click();
			if (refused) {
				// The mock's own words.
				await expect(page.getByText('forbidden', { exact: true })).toBeVisible();
				expect((await accessState(page)).deleted).toHaveLength(0);
			} else {
				await expect.poll(async () => (await accessState(page)).deleted.length).toBeGreaterThan(0);
			}
		},
	);
}

test('the model stays read-only beside the graph', async ({ page }) => {
	await open(page);
	await page.getByRole('button', { name: /^Model DSL/ }).click();
	await expect(page.getByText('define can_read_data: reader')).toBeVisible();
	await expect(page.locator('textarea')).toHaveCount(0);
});

test('a person exports an answer as an .fga.yaml test', async ({ page, context }) => {
	await open(page);
	await ask(page, 'Why…', {
		Subject: 'user:alice',
		Permission: 'can_read_data',
		Object: 'table:db1$t',
	});
	await expect(page.getByText('ALLOWED')).toBeVisible();

	await expect(page.getByText('Commit as a test')).toBeVisible();
	const exported = page.getByRole('region', { name: 'The verdict as an .fga.yaml test' });
	// The object's tuples are read a moment later, so wait for them.
	await expect(exported).toContainText('relation: parent');
	const yaml = await exported.innerText();
	// It must paste into `model.fga.yaml` as it is.
	expect(yaml).toContain('tests:');
	expect(yaml).toContain('check:');
	expect(yaml).toContain('- user: "user:alice"');
	expect(yaml).toContain(`object: "${TABLE}"`);
	expect(yaml).toContain('assertions: { can_read_data: true }');

	// `fga model test` reads only the tuples in the file, so the test fails if the export leaves them out.
	expect(yaml).toContain('tuples:');
	expect(yaml).toContain('relation: parent');

	await context.grantPermissions(['clipboard-read', 'clipboard-write']);
	await page.getByRole('button', { name: 'Copy the test as .fga.yaml' }).click();
	await expect(page.getByRole('button', { name: 'Copied the test as .fga.yaml' })).toBeVisible();
	expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(yaml);
});

test('the grant dialog says what a grant would change before it is made, and when that is nothing', async ({
	page,
}) => {
	await open(page);
	await ask(page, 'Why…', {
		Subject: 'user:alice',
		Permission: 'can_read_data',
		Object: 'table:db1$t',
	});
	await expect(page.getByText('ALLOWED')).toBeVisible();

	await page.getByRole('button', { name: 'Grant' }).click();
	await page.getByLabel('Grant to').fill('user:carol');
	await page.getByLabel('Permission to grant').click();
	await page.getByRole('option', { name: 'reader', exact: true }).click();
	await page.getByRole('button', { name: 'Simulate' }).click();

	// Denied without the grant and allowed with it.
	await expect(page.getByText('Grants access.')).toBeVisible();
	const simulated = await accessState(page);
	expect(simulated.simulateBodies.at(-1)).toMatchObject({
		user: 'user:carol',
		relation: 'reader',
		object: TABLE,
	});
	const sent = simulated.simulateBodies.at(-1);
	expect(Array.isArray(sent?.hypothetical) ? sent.hypothetical.length : 0).toBe(1);
	expect(simulated.written).toHaveLength(0);
});

// Grants with a time limit. A condition that is lost anywhere on the way makes the grant permanent without an error.

test('a person may give a grant an end where the model allows one', async ({ page }) => {
	await open(page);
	await ask(page, 'Why…', {
		Subject: 'user:alice',
		Permission: 'can_read_data',
		Object: 'table:db1$t',
	});
	await expect(page.getByText('ALLOWED')).toBeVisible();
	await page.getByRole('button', { name: 'Grant' }).click();

	await expect(page.getByText('Time-box this grant')).toBeVisible();
	await page.getByLabel('Time-box this grant').check();

	// The model's parameter types decide the inputs: presets for a duration, a field for a timestamp.
	await expect(page.getByRole('button', { name: '4h', exact: true })).toBeVisible();
	await expect(page.getByText('grant_duration')).toBeVisible();
	// Each check supplies `current_time`. Stored in the grant, it would never move and the grant would not expire.
	await expect(page.getByText('current_time')).toHaveCount(0);
});

test('a time-boxed grant sends its condition to the store, and says its window where it is listed', async ({
	page,
}) => {
	await page.request.post(`${MOCK_CATALOG}/__mock/access/tuple`, {
		data: {
			bearer: token,
			tuple: {
				user: 'user:temp',
				relation: 'reader',
				object: 'table:db1$t',
				condition: {
					name: 'non_expired_grant',
					context: { grant_time: '2026-11-11T19:30:26Z', grant_duration: '1h' },
				},
			},
		},
	});
	await open(page);
	await ask(page, 'Why…', {
		Subject: 'user:alice',
		Permission: 'can_read_data',
		Object: 'table:db1$t',
	});
	await expect(page.getByText('ALLOWED')).toBeVisible();
	await page.getByRole('button', { name: 'Grant' }).click();

	await page.getByLabel('Grant to').fill('user:contractor');
	await page.getByLabel('Permission to grant').click();
	await page.getByRole('option', { name: 'reader', exact: true }).click();
	await page.getByLabel('Time-box this grant').check();
	// Without a duration neither the button nor Enter sends the grant.
	const write = page.getByRole('button', { name: 'Write tuple' });
	await expect(write).toBeDisabled();
	await expect(page.getByRole('button', { name: 'Simulate' })).toBeDisabled();
	await page.getByLabel('Grant to').press('Enter');
	await page.getByRole('button', { name: '4h', exact: true }).click();
	expect((await accessState(page)).written).toHaveLength(0);
	await write.click();

	await expect.poll(async () => (await accessState(page)).written.length).toBeGreaterThan(0);
	const written = (await accessState(page)).written.at(-1);
	expect(written).toMatchObject({
		user: 'user:contractor',
		relation: 'reader',
		object: TABLE,
		condition: { name: 'non_expired_grant' },
	});
	// `name` is for the activity log, and the catalog refuses an unknown field.
	expect(written).not.toHaveProperty('name');
	const ctx = (written as { condition: { context: Record<string, string> } }).condition.context;
	expect(ctx.grant_duration).toBe('4h');
	// An empty start time is sent as the present moment.
	expect(Date.parse(ctx.grant_time ?? '')).not.toBeNaN();
	expect('current_time' in ctx).toBe(false);

	await expect(
		page.locator('li', { has: page.locator('[data-slot="subject"][data-key="temp"]') }),
	).toContainText('Time-boxed for 1h, until 2026-11-11 20:30:26 UTC');
	await page.getByRole('button', { name: /^Activity/ }).click();
	await expect(page.locator('[data-slot="activity-entry"]').first()).toContainText(
		'Grant reader on table:db1$t to user:contractor, time-boxed for 4h, until',
	);
});

test('a conditional grant is visually distinct on the canvas', async ({ page }) => {
	await open(page);
	await ask(page, 'Who can…', { Permission: 'reader', Object: 'table:db1$t' });
	await expect(page.locator('[data-slot="access-node"]').first()).toBeVisible();
	const edges = page.locator('.svelte-flow__edge path.svelte-flow__edge-path');
	const dashed = page.locator('.svelte-flow__edge path[style*="stroke-dasharray"]');
	// Playwright calls a horizontal edge hidden, because its box has no height, so `toBeVisible` fails here.
	await expect(dashed).toHaveCount(1);
	// The permanent grants are drawn without dashes. `count()` does not wait, so it is polled.
	await expect.poll(async () => edges.count()).toBeGreaterThan(1);
});

test('the model view draws the schema, not the tuples', async ({ page }) => {
	await open(page);
	await pressView(page, 'Model schema');

	// The schema has types and relations and no tuples, so no `user:alice`.
	await expect(
		page.locator('[data-slot="access-node"]').filter({ hasText: 'namespace' }).first(),
	).toBeVisible();
	await expect(page.locator('[data-slot="access-node"]').filter({ hasText: 'alice' })).toHaveCount(
		0,
	);
});

test('the model view renders `X from Y`, which the official previewer omits', async ({ page }) => {
	await open(page);
	await pressView(page, 'Model schema');
	// The edge for `owner from parent`.
	await expect(page.getByText('from', { exact: true }).first()).toBeVisible();
});

test('the model view is URL-addressable and survives a reload', async ({ page }) => {
	await open(page);
	await pressView(page, 'Model schema');
	await expect.poll(() => new URL(page.url()).searchParams.get('view')).toBe('model');

	await page.goto(page.url());
	await expect(page.getByRole('heading', { name: 'Users & roles', level: 1 })).toBeVisible({
		timeout: 20_000,
	});
	await expect(page.getByRole('button', { name: 'Model schema' })).toHaveAttribute(
		'aria-pressed',
		'true',
	);
});

test('a run is remembered, re-runnable, and survives a reload', async ({ page }) => {
	await open(page);
	await ask(page, 'Who can…', { Permission: 'reader', Object: 'table:db1$t' });
	await expect(page.getByText(/subject\(s\) hold reader/)).toBeVisible();

	await expect(page.getByText(/^Recent queries/)).toBeVisible();
	await page.getByText(/^Recent queries/).click();
	const entry = page.getByRole('button', { name: /who can reader table:db1\$t/ });
	await expect(entry).toBeVisible();

	await page.reload();
	await expect(page.getByRole('heading', { name: 'Users & roles', level: 1 })).toBeVisible({
		timeout: 20_000,
	});
	await page.getByText(/^Recent queries/).click();
	await expect(page.getByRole('button', { name: /who can reader table:db1\$t/ })).toBeVisible();
});

test('history de-duplicates and re-runs in one click', async ({ page }) => {
	await open(page);
	await ask(page, 'Who can…', { Permission: 'reader', Object: 'table:db1$t' });
	await expect(page.getByText(/subject\(s\) hold reader/)).toBeVisible();
	// The same question again must not add a second entry.
	await page.getByRole('button', { name: 'Run' }).click();
	await page.getByText(/^Recent queries/).click();
	await expect(page.getByRole('button', { name: /who can reader table:db1\$t/ })).toHaveCount(1);

	await page.getByRole('button', { name: 'Why…' }).click();
	await page.getByRole('button', { name: /who can reader table:db1\$t/ }).click();
	await expect.poll(() => new URL(page.url()).searchParams.get('q')).toBe('who');
});

test('history stores nothing the URL does not already carry', async ({ page }) => {
	await open(page);
	await ask(page, 'Who can…', { Permission: 'reader', Object: 'table:db1$t' });
	await expect(page.getByText(/subject\(s\) hold reader/)).toBeVisible();

	// Any script on the origin can read localStorage, so only the question is stored, without the answer.
	const stored = await page.evaluate(() => localStorage.getItem('rask.access.history.v1'));
	expect(stored).not.toBeNull();
	const entries = JSON.parse(stored ?? '[]') as { query: string; label: string; at: number }[];
	expect(entries.length).toBeGreaterThan(0);
	for (const e of entries) {
		expect(Object.keys(e).sort()).toEqual(['at', 'label', 'query']);
		for (const key of new URLSearchParams(e.query).keys()) {
			expect([
				'q',
				'user',
				'relation',
				'object',
				'type',
				'depth',
				'seed',
				'types',
				'rels',
				'view',
				'run',
			]).toContain(key);
		}
	}
});

test('a grant landing elsewhere on the estate redraws the canvas, no reload, no click', async ({
	page,
}) => {
	await open(page);
	const table = page.locator('[data-slot="access-node"]').filter({ hasText: 'db1$t' }).first();
	await table.click();
	await expect(
		page.locator('[data-slot="access-node"]').filter({ hasText: 'bob' }).first(),
	).toBeVisible();
	await expect(
		page.locator('[data-slot="access-node"]').filter({ hasText: 'live-wire' }),
	).toHaveCount(0);

	// The page takes the first read of the events as its starting point, so an event added before it would not count as a
	// change.
	await expect.poll(async () => (await accessState(page)).eventProbes).toBeGreaterThan(0);

	// Another admin grants access: the mock needs both the tuple and the event that the catalog sends for it.
	await page.request.post(`${MOCK_CATALOG}/__mock/access/tuple`, {
		data: {
			bearer: token,
			tuple: { user: 'user:live-wire', relation: 'reader', object: 'table:db1$t' },
		},
	});
	// `bearer` hides the event from the other tests, some of which check the whole feed.
	await page.request.post(`${MOCK_CATALOG}/__mock/add`, {
		data: { bearer: token, action: 'grant_added', object_type: 'grant', object_id: 'table:db1$t' },
	});

	// 15 s, because the events are read every 5 s and the graph after that.
	await expect(
		page.locator('[data-slot="access-node"]').filter({ hasText: 'live-wire' }),
	).toBeVisible({ timeout: 15_000 });
});

test('one person’s grants are listed by object, and one confirmed press takes them all away', async ({
	page,
}) => {
	const ADA = 'dex~ada';
	const door = `/management/v1/access/principals/${ADA}`;
	const ROLE = '6f0c2f3e-1b7a-4c41-9d3e-0a6f2b8c1d09';
	const held = (relation: string, object: string, over: Body = {}) => ({
		user: `user:${ADA}`,
		relation,
		object,
		...over,
	});
	const tuples = [
		held('reader', TABLE, { since: '2026-07-20T10:15:00Z' }),
		held('tagger', TABLE, { since: '2026-07-21T10:15:00Z' }),
		held('admin', 'project:acme'),
		held('writer', 'warehouse:db1', {
			condition: {
				name: 'non_expired_grant',
				context: { grant_time: '2026-07-29T09:00:00Z', grant_duration: '4h' },
			},
		}),
		held('assignee', `role:${ROLE}`),
		{ user: 'project:acme', relation: 'project', object: `role:${ROLE}` },
	];
	for (const tuple of tuples)
		await page.request.post(`${MOCK_CATALOG}/__mock/access/tuple`, {
			data: { bearer: token, tuple },
		});
	const type = (name: string, relations: string[]) =>
		`type ${name}\n  relations\n${relations.map((r) => `    define ${r}: [user, role#assignee]`).join('\n')}\n`;
	await seedFor(page, token, {
		'GET /management/v1/access/model': {
			dsl: [
				'model\n  schema 1.1\n\ntype user\n',
				type('role', ['assignee']),
				type('project', ['admin']),
				type('warehouse', ['writer']),
				type('table', ['reader', 'tagger']),
			].join('\n'),
			authorization_model_id: '01MODEL',
			conditions: {
				non_expired_grant: {
					current_time: 'timestamp',
					grant_time: 'timestamp',
					grant_duration: 'duration',
				},
			},
		},
		'GET /management/v1/projects/acme/roles': {
			roles: [{ id: ROLE, project: 'acme', name: 'curators' }],
		},
		'POST /management/v1/principals/names': {
			names: [{ key: ADA, display_name: 'Ada Lind', email: null }],
			complete: true,
		},
		[`DELETE ${door}`]: {
			status: 409,
			body: { detail: `${ADA} is the last administrator acme reaches` },
		},
	});
	await open(page);
	await page.getByRole('tab', { name: 'person' }).click();
	const person = page.getByRole('region', { name: 'What one person holds' });
	await person.getByRole('combobox', { name: 'Person or account' }).click();
	await page.getByLabel('Person or account: search').fill(ADA);
	await page.getByRole('option', { name: `Use ${ADA}`, exact: true }).click();

	const row = (text: string) => person.getByRole('row').filter({ hasText: text });
	// One line for each grant, under the object's one name.
	await expect(row('db1 › t')).toContainText(/reader.*2026-07-20/s);
	await expect(
		person.getByRole('cell', { name: '2026-07-20', exact: true }).locator('time'),
	).toHaveAttribute('title', '2026-07-20 10:15:00 UTC');
	await expect(row('tagger').getByRole('cell')).toHaveCount(2);
	await expect(row('tagger').getByRole('cell', { name: '2026-07-21', exact: true })).toBeVisible();
	await expect(row('acme › curators')).toContainText('assignee');
	await expect(row('warehouse')).toContainText('writer for 4h, until 2026-07-29 13:00:00 UTC');
	await expect(row('project')).toContainText('admin');

	await person.getByRole('button', { name: 'Take all access away' }).click();
	const dialog = page.getByRole('alertdialog');
	await expect(dialog).toContainText('5 grants on 4 objects');
	await expect(dialog).toContainText('cannot be undone here');
	const confirm = dialog.getByRole('button', { name: 'Take all access away' });
	await expect(confirm).toBeDisabled();
	await dialog.getByRole('textbox').fill('Ada Lind');
	await confirm.click();
	await expect(dialog.getByRole('alert')).toHaveText(
		`${ADA} is the last administrator acme reaches`,
	);

	await seedFor(page, token, {
		[`DELETE ${door}`]: {
			revoked: 5,
			record: {
				principal: ADA,
				kind: 'person',
				deleted_at: '2026-07-29T10:00:00Z',
				deleted_by: 'alice',
			},
		},
		'GET /management/v1/access/tuples': { tuples: [], continuation: null },
	});
	await confirm.click();
	await expect(dialog).toHaveCount(0);
	await expect(person.getByRole('status')).toContainText('5 grants revoked');
	await expect(person).toContainText('holds nothing directly');
});
