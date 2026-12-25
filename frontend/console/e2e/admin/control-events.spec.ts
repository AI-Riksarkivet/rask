import { expect, test } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';

// The Events page, which polls the catalog. A test adds an event to the mock with `POST __mock/add`.

test.use({ timezoneId: 'UTC' });

/** One per test, because the mock keeps its events per bearer. */
let token: string;

const control = (path: string, body: Record<string, unknown> = {}) =>
	fetch(`${MOCK_CATALOG}/__mock/${path}`, {
		method: 'POST',
		headers: { 'content-type': 'application/json' },
		body: JSON.stringify({ ...body, bearer: token }),
	});

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await control('reset');
});

/** When the pages below think it is. */
const NOW = new Date('2023-05-10T15:30:00Z');

test('what happened is one list of sentences by day, which a kind, an hour and a search narrow, and a person’s repeats open', async ({
	page,
}) => {
	await page.clock.setFixedTime(NOW);
	const table = (uuid: string, name: string, minute: number) => ({
		action: 'table_created',
		object_type: 'table',
		object_id: `table:${uuid}`,
		object_name: `acme-wh$raw$${name}`,
		occurred_at: new Date(Date.parse('2023-05-10T14:00:00Z') + minute * 60_000).toISOString(),
	});
	await control('add', {
		action: 'warehouse_deactivated',
		object_type: 'warehouse',
		object_id: 'warehouse:acme-wh',
		occurred_at: '2023-05-09T09:05:00Z',
	});
	await control('add', {
		action: 'grant_revoked',
		object_type: 'grant',
		object_id: 'table:8078bcbc-3d91-4c5e-9d0a-7f1e2b3c4d5e',
		object_name: 'acme-wh$raw$pages',
		// OpenFGA holds the `:` of a key percent-encoded.
		extra: {
			relation: 'reader',
			subject: 'user:kubernetes~system%3Aserviceaccount%3Adefault%3Arask-sa-maintenance',
		},
		occurred_at: '2023-05-09T09:10:00Z',
	});
	await control('add', table('u1', 'one', 0));
	await control('add', table('u2', 'two', 4));
	await page.goto('/admin/events');

	const main = page.getByRole('main');
	await expect(main.getByTestId('changes-reach')).toHaveText(
		'The newest 4 changes, since Tuesday 9 May, 09:05',
	);
	await expect(main.getByRole('heading', { level: 2 })).toHaveText([
		'Today, Wednesday 10 May',
		'Yesterday, Tuesday 9 May',
	]);
	const lines = main.locator('[data-slot="change-line"]');
	await expect(lines).toContainText([
		'14:04 alice created 2 tables in acme-wh › raw',
		'09:10 alice took reader from rask-sa-maintenance on the table acme-wh › raw › pages',
		'09:05 alice deactivated the warehouse acme-wh',
	]);
	await expect(lines.nth(1).getByRole('link', { name: 'acme-wh › raw › pages' })).toHaveAttribute(
		'href',
		/\/tables\/acme-wh%24raw%24pages$/,
	);

	// Open, the line stays open and takes the change that arrives while the page is read.
	await lines
		.nth(0)
		.getByRole('button', { name: /^Open: / })
		.click();
	const single = lines.nth(0).getByRole('list', { name: 'Single changes' });
	await expect(single.getByRole('link')).toHaveText(['two', 'one']);
	await control('add', table('u3', 'three', 8));
	await expect(single.getByRole('link')).toHaveText(['three', 'two', 'one'], { timeout: 15_000 });

	const kinds = main.getByRole('radiogroup', { name: 'Kind of change' });
	await expect(kinds.getByRole('radio')).toHaveText([
		'All 5',
		'Tables 3',
		'Access 1',
		'Namespaces 0',
		'Projects and warehouses 1',
	]);
	await expect(kinds.getByRole('radio', { name: 'Namespaces' })).toBeDisabled();
	await kinds.getByRole('radio', { name: 'Tables' }).click();
	await expect(page).toHaveURL(/\?kind=table$/);
	await expect(lines).toHaveCount(1);
	await kinds.getByRole('radio', { name: 'All' }).click();
	await expect(lines).toHaveCount(3);

	// The oldest hour of the chart, chosen with the keyboard.
	const chart = main.getByRole('figure', { name: 'Changes per hour' });
	await chart.focus();
	await page.keyboard.press('Home');
	await page.keyboard.press('Enter');
	const chip = main.getByRole('button', { name: 'Remove Tue 9 May, 09:00 to 10:00' });
	await expect(chip).toBeVisible();
	await expect(lines).toHaveCount(2);
	await main.getByRole('searchbox', { name: 'Search a person or an object' }).fill('MAINTENANCE');
	await expect(lines).toHaveCount(1);
	await expect(page).toHaveURL(/q=MAINTENANCE/);
	await page.reload();
	await expect(lines).toHaveCount(1);
	await expect(lines).toContainText('took reader from');
	await chip.click();
	await expect(page).toHaveURL(/\/admin\/events\?q=MAINTENANCE$/);

	// The sidebar's groups must be open after a full page load. Awaiting the live feed in the template would keep them
	// hidden.
	const rail = page.locator('[data-slot="sidebar"]');
	for (const row of ['Users & roles', 'Events', 'Workbench']) {
		await expect(rail.getByRole('link', { name: row, exact: true })).toBeVisible();
	}
});

test('a refused feed says so and is not asked again', async ({ page }) => {
	await page.clock.install();
	const polls: string[] = [];
	page.on('request', (req) => {
		if (req.url().includes('/management/v1/events?since=')) polls.push(req.url());
	});
	await control('mode', { mode: 'forbidden' });
	await page.goto('/admin/events');
	await expect(page.getByTestId('read-failed')).toHaveText(
		'The newest changes could not be read: the catalog refused it (HTTP 403).',
		{ timeout: 15_000 },
	);
	// Two poll intervals.
	await page.clock.runFor(5_000);
	await page.clock.runFor(5_000);
	expect(polls).toHaveLength(1);
});

test('the events page and the pages before it share ONE poll of the control feed', async ({
	page,
}) => {
	// The list of warehouses follows the same feed, so a visit there starts the polling. The Events page must not start a
	// second one.
	await page.clock.install();
	await page.goto('/projects/acme/warehouses');
	await expect(page.getByRole('heading', { name: 'Warehouses', level: 1 })).toBeVisible();
	await page
		.getByRole('navigation', { name: 'Pages' })
		.getByRole('link', { name: 'Events', exact: true })
		.click();
	await expect(page.getByText(/^No change to show\./)).toBeVisible({
		timeout: 15_000,
	});
	const polls: string[] = [];
	page.on('request', (req) => {
		if (req.url().includes('/management/v1/events?since=')) polls.push(req.url());
	});
	for (let step = 0; step < 3; step += 1) {
		const polled = page.waitForRequest(/\/management\/v1\/events\?since=/);
		await page.clock.runFor(5_000);
		await (await polled).response();
	}
	// Two pollers would have asked at least five times.
	expect(polls).toHaveLength(3);
});

test('an event that drifted from the contract is counted under the list with why, and the feed keeps ticking', async ({
	page,
}) => {
	// First a page with an event without fields, then a page with a valid one.
	await page.route('**/api/catalog/management/v1/events?since=*', (route) => {
		const since = new URL(route.request().url()).searchParams.get('since');
		const body =
			since === '0'
				? { cursor: 1, reset: false, events: [{}] }
				: {
						cursor: 2,
						reset: false,
						events: [
							{
								event_id: 'e-2',
								occurred_at: '2023-05-10T10:30:00Z',
								action: 'grant_added',
								object_type: 'grant',
								object_id: 'table:db1$t',
								actor: 'user:bob',
								extra: { relation: 'reader', subject: 'user:carol' },
							},
						],
					};
		return route.fulfill({
			status: 200,
			contentType: 'application/json',
			body: JSON.stringify(body),
		});
	});
	await page.goto('/admin/events');
	const unreadable = page.getByTestId('unreadable-events');
	await expect(unreadable).toContainText('1 event could not be read, and is not in this list');
	await expect(page.getByTestId('read-failed')).toHaveCount(0);
	// The unreadable event does not stop the feed.
	await expect(page.locator('[data-slot="change-line"]')).toContainText(
		'bob gave reader to carol',
		{
			timeout: 15_000,
		},
	);
	await unreadable.getByText('1 event could not be read').click();
	await expect(unreadable.getByRole('listitem')).toHaveText(/^One .+\.$/);
});

const REFUSED_LIST = '/management/v1/events-owed/refused?limit=50';
const refused = (id: string, hoursAgo: number, type = 'rask.lineage.dataset.v1') => ({
	event_id: id,
	topic: 'catalog.control.v1',
	type,
	subject: 'table:db1$t',
	refusal: `the stream refused ${id}`,
	owed_at: '2023-05-10T08:00:00Z',
	refused_at: new Date(NOW.getTime() - hoursAgo * 3_600_000).toISOString(),
});
const seed = (routes: Record<string, unknown>) => control('seed', { routes });

test('a refused event is told with its reason and moment, and sending it again takes it off the list or says why not', async ({
	page,
}) => {
	await page.clock.setFixedTime(NOW);
	const list = REFUSED_LIST;
	await seed({
		[`GET ${list}`]: {
			events: [
				refused('evt-a', 3, 'rask.catalog.control.table_dropped.v1'),
				refused('evt-b', 2, 'rask.catalog.control.grant_revoked.v1'),
			],
			next: 2,
		},
		[`GET ${list}&after=2`]: { events: [refused('evt-c', 1)], next: null },
		'POST /management/v1/events-owed/evt-a/retry': { event_id: 'evt-a', state: 'owed' },
		'POST /management/v1/events-owed/evt-c/retry': {
			status: 404,
			body: { detail: "no refused event has the id 'evt-c'" },
		},
	});
	await page.goto('/admin/events');
	const section = page.getByRole('region', { name: 'Refused by the bus' });
	const row = (id: string) => section.getByRole('listitem').filter({ hasText: `refused ${id}` });
	await expect(row('evt-a')).toContainText('Someone dropped the table db1 › t');
	await expect(row('evt-a')).toContainText('Refused 10 May, 12:30: the stream refused evt-a');
	await expect(row('evt-b')).toContainText('Someone took away access to the table db1 › t');
	await section.getByRole('button', { name: 'Show more' }).click();
	// Its envelope does not say which change to the table it was.
	await expect(row('evt-c')).toContainText('Someone changed the table db1 › t');
	await expect(row('evt-c')).toContainText('10 May, 14:30');

	await row('evt-c')
		.getByRole('button', { name: /^Send again/ })
		.click();
	await expect(section.getByRole('alert')).toContainText("no refused event has the id 'evt-c'");

	// Sets what the list answers after the retry, while the retry is under way.
	await page.route('**/management/v1/events-owed/evt-a/retry', async (route) => {
		await seed({ [`GET ${list}`]: { events: [refused('evt-b', 2)], next: 2 } });
		await route.continue();
	});
	await row('evt-a')
		.getByRole('button', { name: /^Send again/ })
		.click();
	await expect(section.getByRole('status')).toContainText('Asked for again');
	await expect(row('evt-a')).toHaveCount(0);
	await expect(row('evt-b')).toBeVisible();
	await expect(row('evt-c')).toBeVisible();
});

test('a refused event is removed once that is confirmed, and an unanswered removal is not called done', async ({
	page,
}) => {
	const dropped = 'rask.catalog.control.table_dropped.v1';
	await seed({
		[`GET ${REFUSED_LIST}`]: {
			events: [refused('evt-a', 3, dropped), refused('evt-b', 2)],
			next: null,
		},
		'DELETE /management/v1/events-owed/evt-a': { status: 503, body: { detail: 'Unavailable' } },
	});
	await page.goto('/admin/events');
	const section = page.getByRole('region', { name: 'Refused by the bus' });
	const row = section.getByRole('listitem').filter({ hasText: 'refused evt-a' });
	const question = page.getByRole('alertdialog', { name: 'Remove this event?' });
	const removals: string[] = [];
	page.on('request', (req) => {
		if (req.method() === 'DELETE') removals.push(req.url());
	});

	await row.getByRole('button', { name: /^Remove/ }).click();
	await expect(question).toContainText('“Someone dropped the table db1 › t” is then never sent');
	await question.getByRole('button', { name: 'Cancel' }).click();
	await expect(question).toBeHidden();
	expect(removals).toEqual([]);

	await row.getByRole('button', { name: /^Remove/ }).click();
	await question.getByRole('button', { name: 'Remove' }).click();
	await expect(section.getByRole('alert')).toHaveText(
		'Not confirmed: the catalog failed (HTTP 503), so “Someone dropped the table db1 › t” may have been removed. Reload to see.',
	);
	await expect(row).toBeVisible();

	await seed({
		'DELETE /management/v1/events-owed/evt-a': { event_id: 'evt-a', state: 'ended' },
		[`GET ${REFUSED_LIST}`]: { events: [refused('evt-b', 2)], next: null },
	});
	await row.getByRole('button', { name: /^Remove/ }).click();
	await question.getByRole('button', { name: 'Remove' }).click();
	await expect(section.getByRole('status')).toHaveText(
		'Removed: “Someone dropped the table db1 › t”. It will never be sent.',
	);
	await expect(section.getByRole('listitem')).toHaveCount(1);
	await expect(row).toHaveCount(0);
});
