import { expect, test, type Locator, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { seed as seedFor } from '../mock-client';
import { MOCK_CATALOG } from '../ports';
import { TABLE, type FixtureTuple } from './access-fixtures';

// The Users & roles page, against the small tuple store of the mock catalog. The store records the requests of each bearer
// at `/__mock/access`. The tests run in parallel against one mock, so each signs in with a bearer of its own.

type Body = Record<string, unknown>;
type AccessState = {
	written: Body[];
	deleted: Body[];
	listUsersBodies: Body[];
	listObjectsBody: Body | null;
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

const accessState = async (page: Page): Promise<AccessState> => {
	const res = await page.request.get(`${MOCK_CATALOG}/__mock/access`, {
		headers: { authorization: `Bearer ${token}` },
	});
	return (await res.json()) as AccessState;
};

const addTuple = async (page: Page, tuple: FixtureTuple): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/access/tuple`, {
		data: { bearer: token, tuple },
	});
};

const open = async (page: Page, query = ''): Promise<void> => {
	await page.goto(`/settings/access${query}`);
	// 20 s, because this page loads Svelte Flow, the largest chunk.
	await expect(page.getByRole('heading', { name: 'Users & roles', level: 1 })).toBeVisible({
		timeout: 20_000,
	});
};

/** Fills a field that offers what it knows and takes what is typed. */
const type = async (page: Page, scope: Page | Locator, label: string, text: string) => {
	await scope.getByRole('combobox', { name: label, exact: true }).click();
	await page.getByLabel(`${label}: search`).fill(text);
	await page.getByRole('option', { name: `Use ${text}`, exact: true }).click();
};

const ask = async (
	page: Page,
	question: 'Can they, and why?' | 'Who can?' | 'What can they do it to?',
	fields: Partial<Record<'Person or role' | 'What they do' | 'Object', string>>,
): Promise<void> => {
	const form = page.getByRole('form', { name: 'Ask who can do what' });
	await form.getByRole('radio', { name: question }).click();
	for (const [label, value] of Object.entries(fields)) await type(page, form, label, value);
	await form.getByRole('button', { name: 'Ask', exact: true }).click();
};

const asked = (question: Record<string, string>): string =>
	`?${new URLSearchParams({ tab: 'explorer', ...question })}`;

const READS = { relation: 'can_read_data', object: 'table:acme$gold$orders' };

const nodes = (page: Page): Locator => page.locator('[data-slot="access-node"]');

/** Opens the table in the graph, with the panel that lists the grants on it. */
const openTable = async (page: Page): Promise<Locator> => {
	await open(page, asked({ from: 'table:acme$gold$orders' }));
	await nodes(page).filter({ hasText: 'orders' }).click();
	const panel = page.getByTestId('node-panel');
	await expect(panel.getByRole('listitem').first()).toBeVisible();
	return panel;
};

test('a question about one person is answered in a sentence, with the path of each grant behind it', async ({
	page,
}) => {
	await addTuple(page, { user: 'user:dana', relation: 'owner', object: 'namespace:acme$gold' });
	await open(page, '?tab=explorer');
	await ask(page, 'Can they, and why?', {
		'Person or role': 'dana',
		'What they do': 'can_read_data',
		Object: 'table:acme$gold$orders',
	});
	const answer = page.getByRole('region', { name: 'The answer' });
	const says = async (): Promise<void> => {
		await expect(page.getByTestId('answer')).toHaveText('dana can read table acme › gold › orders');
		await expect(answer.getByRole('img', { name: 'Yes' })).toBeVisible();
		await expect(answer).toContainText(
			'dana is an owner of namespace gold, and everything in it inherits that.',
		);
		await expect(answer.getByTestId('access-path').getByRole('listitem')).toHaveText([
			'Person dana',
			'owner Namespace gold',
			'holds Table orders',
		]);
	};
	await says();
	// The question is in the address, so a link gives the same answer.
	await expect(page).toHaveURL((url) => url.searchParams.get('q') === 'why');
	await page.goto(page.url());
	await says();

	await open(
		page,
		asked({ q: 'why', user: 'bob', relation: 'owner', object: 'table:acme$gold$orders' }),
	);
	await expect(page.getByTestId('answer')).toHaveText(
		'bob is not an owner of table acme › gold › orders',
	);
	await expect(answer.getByRole('img', { name: 'No' })).toBeVisible();
	await expect(answer).toContainText('What they hold does not give it:');
	await expect(answer).toContainText('bob is a reader of this table.');

	// A level that lets nobody see the namespace is not why bob sees it.
	await addTuple(page, { user: 'user:bob', relation: 'tagger', object: 'namespace:acme$gold' });
	await open(
		page,
		asked({ q: 'why', user: 'bob', relation: 'can_get_metadata', object: 'namespace:acme$gold' }),
	);
	await expect(page.getByTestId('answer')).toHaveText('bob can see namespace acme › gold');
	await expect(answer).toContainText(
		'A grant on something in the namespace lets them see it. None on the namespace itself, or on what contains it, does.',
	);
});

test('who can do something is a row for each person, which opens to say why', async ({ page }) => {
	await open(page, '?tab=explorer');
	await ask(page, 'Who can?', {
		'What they do': 'can_read_data',
		Object: 'table:acme$gold$orders',
	});
	await expect(page.getByTestId('answer')).toHaveText(
		'2 people and accounts can read table acme › gold › orders',
	);
	const people = page.getByRole('table', { name: 'Who can' });
	await expect(people.locator('tr[data-key]')).toHaveText([
		/alice\s+Owner of this table/,
		/bob\s+Reader of this table/,
	]);
	await people.getByRole('button', { name: 'Why bob' }).click();
	await expect(people).toContainText('bob is a reader of this table.');
	await expect(people.getByRole('link', { name: 'Everything bob holds' })).toHaveAttribute(
		'href',
		/person=bob/,
	);
	expect((await accessState(page)).listUsersBodies[0]).toMatchObject(READS);

	// Alice and Bob see the namespace too, by what they hold on the table in it.
	await addTuple(page, { user: 'user:dana', relation: 'reader', object: 'namespace:acme$gold' });
	await ask(page, 'Who can?', {
		'What they do': 'can_get_metadata',
		Object: 'namespace:acme$gold',
	});
	await expect(page.getByTestId('answer')).toHaveText(
		'1 person or account can see namespace acme › gold',
	);
	await expect(people.locator('tr[data-key]')).toHaveText([/dana\s+Reader of this namespace/]);
	await expect(
		page.getByText(
			'Whoever has access to something in this namespace sees the namespace too, and is not in this list.',
		),
	).toBeVisible();
});

test('what someone can do something to is a list of objects, each with its why', async ({
	page,
}) => {
	await open(page, '?tab=explorer');
	await ask(page, 'What can they do it to?', { 'What they do': 'can_read_data' });
	await expect(page.getByTestId('answer')).toHaveText('alice can read 2 tables');
	const found = page.getByRole('table', { name: 'What they can do it to' });
	await expect(
		found.getByRole('link', { name: 'acme › gold › returns', exact: true }),
	).toBeVisible();
	expect((await accessState(page)).listObjectsBody).toMatchObject({
		user: 'alice',
		relation: 'can_read_data',
		type: 'table',
	});
	await found.getByRole('link', { name: 'Why acme › gold › orders' }).click();
	await expect(page.getByTestId('answer')).toHaveText('alice can read table acme › gold › orders');
});

test('a list the store cut short says there may be more, never that there is', async ({ page }) => {
	await seedFor(page, token, {
		'POST /management/v1/access/list-users': {
			users: ['user:alice'],
			object: TABLE,
			name: 'acme$gold$orders',
			relation: 'can_read_data',
			user_type: 'user',
			user_relation: null,
			truncated: true,
		},
		'POST /management/v1/access/list-objects': {
			objects: [TABLE],
			names: { [TABLE]: 'acme$gold$orders' },
			user: 'user:alice',
			relation: 'can_read_data',
			type: 'table',
			truncated: true,
		},
	});
	const more = page.getByText('so there may be more.');
	await open(page, asked({ q: 'who', ...READS }));
	await expect(page.getByTestId('answer')).toHaveText(
		'At least 1 person or account can read table acme › gold › orders',
	);
	await expect(more).toBeVisible();
	await open(page, asked({ q: 'what', user: 'alice', relation: 'can_read_data', type: 'table' }));
	await expect(page.getByTestId('answer')).toHaveText('alice can read at least 1 table');
	await expect(more).toBeVisible();

	const panel = await openTable(page);
	await panel
		.getByRole('listitem')
		.filter({ hasText: 'alice' })
		.getByRole('button', { name: 'Take back' })
		.click();
	await expect(page.getByRole('alertdialog')).toContainText(
		'At least 1 person or account holds it here now.',
	);
});

test('the graph starts with what the reader holds, and a name opens the grants around it', async ({
	page,
}) => {
	const reads: URLSearchParams[] = [];
	page.on('request', (req) => {
		const url = new URL(req.url());
		if (url.pathname.endsWith('/management/v1/access/tuples') && req.method() === 'GET')
			reads.push(url.searchParams);
	});
	await addTuple(page, {
		user: 'user:erin',
		relation: 'reader',
		object: 'table:acme$gold$returns',
	});
	await open(page, '?tab=explorer');
	const table = nodes(page).filter({ hasText: 'orders' });
	// The reader, alice, owns the table. Bob is not joined to her directly.
	await expect(table).toBeVisible();
	expect(new Set(reads.map(String)).size, 'a read sent twice').toBe(reads.length);
	await expect(nodes(page).filter({ hasText: 'bob' })).toHaveCount(0);
	const panel = page.getByTestId('node-panel');
	await nodes(page).filter({ hasText: 'alice' }).click();
	await expect(panel).toContainText(
		'A person’s grants are kept on each object they open, which the graph draws.',
	);
	await expect(panel.getByRole('button', { name: 'Give access' })).toHaveCount(0);

	await table.click();
	await expect(nodes(page).filter({ hasText: 'bob' })).toBeVisible();
	// The tuple that puts the table in its namespace is no grant, and taking it away would cut the table off.
	await expect(panel.getByRole('listitem')).toHaveText([
		/^\s*alice\s+owner/,
		/^\s*bob\s+reader/,
		/^\s*contractor\s+reader for 4h, until 29 Jul 2023, 13:00/,
	]);
	// Every read names an object or a person; none asks for the whole store.
	expect(reads.length).toBeGreaterThan(0);
	for (const q of reads) expect(q.has('object') || q.has('user')).toBe(true);

	// The catalog resolves a name given as an object, so the graph starts at the table's uuid object.
	await type(page, page, 'Draw the grants around', 'table:acme$gold$returns');
	await expect(page).toHaveURL(/from=table/);
	await expect(nodes(page).filter({ hasText: 'returns' })).toBeVisible();
	await expect(nodes(page).filter({ hasText: 'erin' })).toBeVisible();
	await expect(nodes(page).filter({ hasText: 'alice' })).toHaveCount(0);
});

test('managed access is no grant: the panel says what it takes from owners, and nobody holds it', async ({
	page,
}) => {
	// The catalog stores the switch as a grant to everyone.
	await addTuple(page, {
		user: 'user:*',
		relation: 'managed_access',
		object: 'namespace:acme$gold',
	});
	await open(page, asked({ from: 'namespace:acme$gold' }));
	await nodes(page)
		.filter({ hasText: /^\s*Namespace/ })
		.click();
	const panel = page.getByTestId('node-panel');
	await expect(panel).toContainText(
		'Managed access is on here: owning something in this namespace does not let anybody give access to it.',
	);
	await expect(panel).toContainText('Nothing is granted on it.');
	await expect(panel.getByRole('button', { name: 'Take back' })).toHaveCount(0);
});

test('the filter narrows what is drawn, with no new read', async ({ page }) => {
	await openTable(page);
	await expect(nodes(page).filter({ hasText: 'bob' })).toBeVisible();
	const drawn = await nodes(page).count();
	const reads: string[] = [];
	page.on('request', (req) => {
		if (req.url().includes('/management/v1/access/')) reads.push(req.url());
	});
	await page.getByRole('button', { name: 'Filter', exact: true }).click();
	await page.getByRole('checkbox', { name: 'Show people' }).click();
	await expect(nodes(page).filter({ hasText: /^\s*Namespace/ })).toHaveCount(0);
	expect(await nodes(page).count()).toBeLessThan(drawn);
	await page.getByRole('button', { name: 'Show all' }).click();
	await expect(nodes(page)).toHaveCount(drawn);
	expect(reads).toEqual([]);
});

test('a grant is taken back in the panel, after a question that says how many hold the level', async ({
	page,
}) => {
	// The catalog's own bookkeeping, which it refuses to delete.
	await addTuple(page, {
		user: 'tuple_migration:m1',
		relation: 'tuple_migration',
		object: 'table:acme$gold$orders',
	});
	const refuse = (failWrites: boolean) =>
		page.request.post(`${MOCK_CATALOG}/__mock/access/config`, {
			data: { bearer: token, failWrites },
		});
	await refuse(true);
	const panel = await openTable(page);
	await expect(panel).not.toContainText('tuple_migration');
	const question = page.getByRole('alertdialog', {
		name: 'Take back owner on table acme › gold › orders?',
	});
	const takeBack = async (): Promise<void> => {
		await panel
			.getByRole('listitem')
			.filter({ hasText: 'alice' })
			.getByRole('button', { name: 'Take back' })
			.click();
		await expect(question).toContainText('alice loses what this grant gives.');
		await expect(question).toContainText('1 person or account holds it here now.');
		await question.getByRole('button', { name: 'Take back' }).click();
	};
	await takeBack();
	await expect(panel.getByRole('alert')).toHaveText(
		'Owner was not taken back: only an estate admin may change a grant here.',
	);
	expect((await accessState(page)).deleted).toEqual([]);

	await refuse(false);
	await takeBack();
	await expect(panel.getByRole('status')).toHaveText(
		'Taken back: owner on table acme › gold › orders, from alice.',
	);
	await expect(panel.getByRole('listitem').filter({ hasText: 'alice' })).toHaveCount(0);
	expect((await accessState(page)).deleted).toMatchObject([
		{ user: 'user:alice', relation: 'owner', object: TABLE },
	]);
});

test('the model is drawn without anybody in it, and is there to read as it is written', async ({
	page,
}) => {
	await open(page, '?tab=explorer');
	await page.getByRole('radio', { name: 'The model' }).click();
	const graph = page.getByRole('region', { name: 'The graph' });
	await expect(graph.locator('code').first()).toHaveText('define can_read_data: reader');
	await expect(nodes(page).filter({ hasText: 'reader' }).first()).toBeVisible();
	await expect(nodes(page).filter({ hasText: 'alice' })).toHaveCount(0);
	// `owner from parent`: the namespace's owner.
	await expect(
		nodes(page)
			.filter({ hasText: /namespace/i })
			.first(),
	).toBeVisible();
	await graph.getByRole('button', { name: 'The whole model as it is written' }).click();
	await expect(graph.getByLabel('The authorization model')).toContainText(
		'define owner: [user, role#assignee] or owner from parent',
	);
	await expect(graph.getByRole('textbox')).toHaveCount(0);
});

test('an answer is kept as a test of the model, with the grants it rests on', async ({
	page,
	context,
}) => {
	await context.grantPermissions(['clipboard-read', 'clipboard-write']);
	await open(page, asked({ q: 'why', user: 'alice', ...READS }));
	await page
		.getByRole('button', { name: 'Keep this answer as a test of the authorization model' })
		.click();
	const exported = page.getByRole('region', { name: 'The answer as an .fga.yaml test' });
	// It must paste into `model.fga.yaml` as it is.
	const yaml = await exported.innerText();
	expect(yaml).toContain('tests:');
	expect(yaml).toContain('- user: "user:alice"');
	expect(yaml).toContain(`object: "${TABLE}"`);
	expect(yaml).toContain('assertions: { can_read_data: true }');
	// `fga model test` reads only the tuples in the file.
	expect(yaml).toContain('relation: owner');
	expect(yaml).toContain('relation: parent');
	await page.getByRole('button', { name: 'Copy the test as .fga.yaml' }).click();
	await expect(page.getByRole('button', { name: 'Copied the test as .fga.yaml' })).toBeVisible();
	expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(yaml);
});

test('a grant can be tried first, and the answer says when it would change nothing', async ({
	page,
}) => {
	const panel = await openTable(page);
	await panel.getByRole('button', { name: 'Give access' }).click();
	const dialog = page.getByRole('dialog', { name: 'Give access to table acme › gold › orders' });
	await type(page, dialog, 'Person or role', 'carol');
	await dialog.getByLabel('Access level').click();
	await page.getByRole('option', { name: 'Reader', exact: true }).click();
	const tryIt = dialog.getByRole('button', { name: 'Try it first' });
	await tryIt.click();
	await expect(dialog).toContainText('They do not hold this now, and the grant gives it to them.');
	// Another person, so the answer is asked for again.
	await type(page, dialog, 'Person or role', 'bob');
	await expect(dialog).not.toContainText('the grant gives it to them');
	await tryIt.click();
	await expect(dialog).toContainText('Nothing: they hold this here already.');
	expect((await accessState(page)).written).toEqual([]);

	// Opened again, it holds nothing of the last time.
	await dialog.getByRole('button', { name: 'Cancel' }).click();
	await expect(dialog).toHaveCount(0);
	await panel.getByRole('button', { name: 'Give access' }).click();
	await expect(dialog.getByRole('combobox', { name: 'Person or role' })).not.toContainText('bob');
	await expect(dialog.getByLabel('Access level')).toContainText('Pick a level');
});

// A condition that is lost anywhere on the way makes the grant permanent without an error.
test('a grant that ends by itself sends its condition, and says its window wherever it is shown', async ({
	page,
}) => {
	const panel = await openTable(page);
	const ends = page.locator('[data-slot="access-edge"]').getByLabel('ends by itself');
	await expect(ends).toHaveCount(1);
	await panel.getByRole('button', { name: 'Give access' }).click();
	const dialog = page.getByRole('dialog', { name: 'Give access to table acme › gold › orders' });
	await type(page, dialog, 'Person or role', 'dana');
	await dialog.getByLabel('Access level').click();
	await page.getByRole('option', { name: 'Reader', exact: true }).click();
	await dialog.getByRole('checkbox', { name: 'End it by itself' }).click();
	// Without a duration there is nothing to send.
	const give = dialog.getByRole('button', { name: 'Give access' });
	await expect(give).toBeDisabled();
	await expect(dialog.getByRole('button', { name: 'Try it first' })).toBeDisabled();
	await dialog.getByRole('button', { name: '4h', exact: true }).click();
	await give.click();
	await expect(dialog).toHaveCount(0);
	await expect(panel.getByRole('status')).toHaveText(
		'Given: reader on table acme › gold › orders, to dana.',
	);

	const [written] = (await accessState(page)).written;
	expect(written).toMatchObject({
		user: 'dana',
		relation: 'reader',
		object: TABLE,
		condition: { name: 'non_expired_grant' },
	});
	// `name` is for the activity log, and the catalog refuses an unknown field.
	expect(written).not.toHaveProperty('name');
	const { context } = (written as { condition: { context: Record<string, string> } }).condition;
	expect(context.grant_duration).toBe('4h');
	expect(Date.parse(context.grant_time ?? '')).not.toBeNaN();
	// Each check supplies the present time. Stored in the grant, it would never move and the grant would not end.
	expect(context).not.toHaveProperty('current_time');

	await page.getByRole('button', { name: /^Activity/ }).click();
	await expect(page.locator('[data-slot="activity-center-entry"]').first()).toContainText(
		/Grant reader on table:acme\$gold\$orders to dana.* for 4h, until/,
	);
});

test('the questions asked lately are links in words, kept in the browser without their answers', async ({
	page,
}) => {
	await open(page, '?tab=explorer');
	await ask(page, 'Who can?', {
		'What they do': 'can_read_data',
		Object: 'table:acme$gold$orders',
	});
	await expect(page.getByTestId('answer')).toBeVisible();
	const lately = page.getByRole('button', { name: 'Asked lately' });
	const question = page.getByRole('link', { name: 'Who can read table acme › gold › orders?' });
	// The same question again adds no second entry.
	await page.getByRole('button', { name: 'Ask', exact: true }).click();
	await ask(page, 'Can they, and why?', {});
	await expect(page.getByTestId('answer')).toContainText('alice');
	await lately.click();
	await expect(question).toHaveCount(1);
	await question.click();
	await expect(page.getByTestId('answer')).toContainText('2 people and accounts');

	// Any script on the origin can read localStorage.
	const stored = await page.evaluate(() => localStorage.getItem('rask.access.history.v1'));
	const kept = (JSON.parse(stored ?? '[]') as string[]).map((q) =>
		Object.fromEntries(new URLSearchParams(q)),
	);
	expect(kept).toEqual([
		{ q: 'why', user: 'alice', ...READS },
		{ q: 'who', ...READS },
	]);
	await lately.click();
	await page.getByRole('button', { name: 'Forget these' }).click();
	await expect(lately).toHaveCount(0);
});

test('a grant made elsewhere is drawn by itself', async ({ page }) => {
	await openTable(page);
	await expect(nodes(page).filter({ hasText: 'live-wire' })).toHaveCount(0);
	// The page takes the first read of the events as its starting point, so an event added before it would not count as a
	// change.
	await expect.poll(async () => (await accessState(page)).eventProbes).toBeGreaterThan(0);
	await addTuple(page, {
		user: 'user:live-wire',
		relation: 'reader',
		object: 'table:acme$gold$orders',
	});
	// `bearer` hides the event from the other tests, some of which check the whole feed.
	await page.request.post(`${MOCK_CATALOG}/__mock/add`, {
		data: {
			bearer: token,
			action: 'grant_added',
			object_type: 'grant',
			object_id: 'table:acme$gold$orders',
		},
	});
	// 15 s, because the events are read every 5 s and the graph after that.
	await expect(nodes(page).filter({ hasText: 'live-wire' })).toBeVisible({ timeout: 15_000 });
});

test('a grant that two roles lead to is one line of what the person holds, and a role keeps its name where a later read fails', async ({
	page,
}) => {
	const [day, night, staff] = [
		'0b1c2d3e-4f5a-4b6c-8d7e-8f9a0b1c2d31',
		'0b1c2d3e-4f5a-4b6c-8d7e-8f9a0b1c2d32',
		'0b1c2d3e-4f5a-4b6c-8d7e-8f9a0b1c2d33',
	];
	const names = { [day]: 'day', [night]: 'night', [staff]: 'staff' };
	for (const role of [day, night, staff])
		await addTuple(page, { user: 'project:acme', relation: 'project', object: `role:${role}` });
	for (const role of [day, night]) {
		await addTuple(page, { user: 'user:dex~ada', relation: 'assignee', object: `role:${role}` });
		await addTuple(page, {
			user: `role:${role}#assignee`,
			relation: 'assignee',
			object: `role:${staff}`,
		});
	}
	await addTuple(page, { user: `role:${staff}#assignee`, relation: 'reader', object: TABLE });
	await seedFor(page, token, {
		'GET /management/v1/projects/acme/roles': {
			roles: Object.entries(names).map(([id, name]) => ({ id, project: 'acme', name })),
		},
	});
	await page.clock.install();
	await open(page, '?person=dex~ada');
	await expect(page.getByTestId('person-summary')).toContainText(
		'dex~ada holds 2 grants of their own and 3 through a role, on 4 objects.',
	);
	const rows = page.getByRole('table', { name: 'Everything dex~ada holds' }).getByRole('row');
	const lines = [
		/^Kind/,
		/acme › day\s+Member\s+Their own grant/,
		/acme › night\s+Member\s+Their own grant/,
		/acme › staff\s+Member\s+Role day/,
		/^\s*Member\s+Role night/,
		/acme › gold › orders\s+Reader\s+Role staff/,
	];
	await expect(rows).toHaveText(lines);

	await seedFor(page, token, {
		'GET /management/v1/projects/acme/roles': {
			status: 503,
			body: { detail: 'Service Unavailable' },
		},
	});
	await page.clock.fastForward('00:10');
	await page.getByRole('tab', { name: 'Explorer' }).click();
	await expect(rows).toHaveCount(0);
	await page.goBack();
	await expect(page.getByTestId('out-of-date')).toBeVisible();
	await expect(rows).toHaveText(lines);
});

test('the page opens on a person: what they hold, a line for each grant, and one confirmed press takes it all away', async ({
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
		held('reader', TABLE, { since: '2023-07-20T10:15:00Z' }),
		held('tagger', TABLE, { since: '2023-07-21T10:15:00Z' }),
		held('admin', 'project:acme'),
		held('writer', 'warehouse:acme', {
			condition: {
				name: 'non_expired_grant',
				context: { grant_time: '2023-07-29T09:00:00Z', grant_duration: '4h' },
			},
		}),
		held('assignee', `role:${ROLE}`),
		{ user: 'project:acme', relation: 'project', object: `role:${ROLE}` },
	];
	for (const tuple of tuples) await addTuple(page, tuple);
	await addTuple(page, { user: 'user:dex~alice', relation: 'admin', object: 'project:acme' });
	await seedFor(page, token, {
		'GET /management/v1/me': { ...ME_ADMIN, sub: 'dex~alice' },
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
	const person = page.getByRole('region', { name: 'What one person holds' });
	// It starts with the reader.
	await expect(page.getByTestId('person-summary')).toContainText(
		'dex~alice (you) holds 1 grant of their own',
	);
	await type(page, person, 'Person or account', ADA);
	await expect(page.getByTestId('person-summary')).toContainText(
		'Ada Lind holds 5 grants of their own, on 4 objects.',
	);

	const row = (text: string) => person.getByRole('row').filter({ hasText: text });
	// One line for each grant, under the object's one name.
	await expect(row('acme › gold › orders').first()).toContainText(/Reader.*20 Jul 2023/s);
	await expect(
		person.getByRole('cell', { name: '20 Jul 2023', exact: true }).locator('time'),
	).toHaveAttribute('title', '2023-07-20 10:15:00 UTC');
	await expect(row('Tagger').getByRole('cell', { name: '21 Jul 2023', exact: true })).toBeVisible();
	await expect(row('curators')).toContainText('Member');
	await expect(row('Warehouse')).toContainText('Writer for 4h, until 29 Jul 2023, 13:00');
	await expect(row('Project')).toContainText('Admin');

	await person.getByRole('button', { name: 'Take all access away' }).click();
	const dialog = page.getByRole('alertdialog');
	await expect(dialog).toContainText(`5 grants made to ${ADA}`);
	await expect(dialog).toContainText('cannot be undone here');
	const confirm = dialog.getByRole('button', { name: 'Take all access away' });
	await expect(confirm).toBeDisabled();
	await dialog.getByRole('textbox').fill('Ada Lind');
	await confirm.click();
	await expect(dialog.getByRole('alert')).toHaveText(
		`The catalog refused it: ${ADA} is the last administrator acme reaches.`,
	);
	await seedFor(page, token, {
		[`DELETE ${door}`]: { status: 503, body: { detail: 'Service Unavailable' } },
	});
	await confirm.click();
	await expect(dialog.getByRole('alert')).toHaveText(
		'Not confirmed: the catalog failed (HTTP 503), so some grants may already be taken back. Trying again is safe: it is done once.',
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
	await expect(person.getByRole('status')).toContainText('5 grants taken back.');
	await expect(person).toContainText('Ada Lind holds nothing.');
});
