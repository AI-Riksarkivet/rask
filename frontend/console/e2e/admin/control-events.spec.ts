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

test('renders recent control-plane events on load', async ({ page }) => {
	await control('add', {
		action: 'warehouse_deactivated',
		object_type: 'warehouse',
		object_id: 'warehouse:acme',
		actor: 'user:alice',
	});
	await control('add', {
		action: 'grant_revoked',
		object_type: 'grant',
		object_id: 'table:8078bcbc-3d91-4c5e-9d0a-7f1e2b3c4d5e',
		object_name: 'annotations$acme$wb97-readback_261dba063a58',
		actor: 'user:dex~08a8684b-db88-4b73-90a9-3cd1661f5466',
		// OpenFGA holds the `:` of a key percent-encoded.
		extra: {
			relation: 'reader',
			subject: 'user:kubernetes~system%3Aserviceaccount%3Adefault%3Arask-sa-maintenance',
		},
	});
	await control('add', {
		action: 'role_updated',
		object_type: 'role',
		object_id: 'role:6f1c2b8e-1d2a-4c3b-9e8f-0a1b2c3d4e5f',
		actor: 'user:alice',
		extra: { project: 'acme', name: 'stewards', before: 'curate gold', after: 'keep gold' },
	});
	await control('add', {
		action: 'label_defined',
		object_type: 'label',
		object_id: 'label:0e9d8c7b-6a5f-4e3d-8c2b-1a0f9e8d7c6b',
		actor: 'user:alice',
		extra: { project: 'acme', name: 'secrecy', renamed_from: 'sensitivity' },
	});
	await page.setViewportSize({ width: 1440, height: 900 });
	await page.goto('/admin/events');
	await expect(page.locator('li', { hasText: 'role updated' })).toContainText(
		'role stewards of project acme: described as “keep gold”, was “curate gold”',
	);
	await expect(page.locator('li', { hasText: 'label renamed' })).toContainText(
		'label sensitivity of project acme is now secrecy',
	);
	await expect(page.getByText('warehouse deactivated')).toBeVisible({ timeout: 15_000 });
	await expect(page.getByText('warehouse:acme')).toBeVisible();
	const grant = page.locator('li', { hasText: 'grant revoked' });
	await expect(grant).not.toContainText('8078bcbc');
	await expect(grant).toContainText('reader from rask-sa-maintenance');
	await expect(
		grant.getByRole('button', {
			name: 'Copy kubernetes~system:serviceaccount:default:rask-sa-maintenance',
		}),
	).toBeVisible();
	await expect(grant).not.toContainText('user:');
	const actor = grant.locator('[data-slot="control-event-actor"] [data-slot="subject"]');
	await expect(actor).toContainText('dex~08a8684b-db88-4b73-90a9-3cd1661f5466');
	await expect(actor.getByRole('button')).toBeVisible();
	// For each part of the row, how many lines it takes and whether it is cut off.
	const drawn = await grant.evaluate((li) => {
		const textOf = (wanted: string): Text | null => {
			const walker = document.createTreeWalker(li, NodeFilter.SHOW_TEXT);
			for (let n = walker.nextNode(); n !== null; n = walker.nextNode())
				if (n.textContent?.trim() === wanted) return n as Text;
			return null;
		};
		const measure = (text: Text | null) => {
			if (text === null || text.parentElement === null) return null;
			const range = document.createRange();
			range.selectNodeContents(text);
			const canvas = document.createElement('canvas').getContext('2d')!;
			canvas.font = getComputedStyle(text.parentElement).font;
			const rects = range.getClientRects();
			return {
				lines: rects.length,
				fullWidth:
					rects.length === 1 &&
					rects[0]!.width >= canvas.measureText(text.textContent!.trim()).width - 1,
			};
		};
		const id = li.querySelector<HTMLElement>(
			'[data-slot="control-event-actor"] [data-slot="subject-id"]',
		)!;
		return {
			from: measure(textOf('from')),
			by: measure(textOf('by')),
			object: measure(textOf('annotations$acme$wb97-readback_261dba063a58')),
			actorCut: id.scrollWidth > id.clientWidth,
			actorLines: id.getClientRects().length,
		};
	});
	expect(drawn).toEqual({
		from: { lines: 1, fullWidth: true },
		by: { lines: 1, fullWidth: true },
		object: { lines: 1, fullWidth: true },
		actorCut: false,
		actorLines: 1,
	});
	await expect(grant.locator('time')).toHaveText('2026-07-23 10:30:00 UTC');
	// The sidebar's groups must be open after a full page load. Awaiting the live feed in the template would keep them
	// hidden.
	const rail = page.locator('[data-slot="sidebar"]');
	for (const row of ['Users & roles', 'Events', 'Workbench']) {
		await expect(rail.getByRole('link', { name: row, exact: true })).toBeVisible();
	}
});

test('live-updates when a governance mutation happens elsewhere', async ({ page }) => {
	await page.goto('/admin/events');
	// The stream drops a change once it is old enough, so an empty feed does not mean that nothing ever changed.
	await expect(
		page.getByText(/^No governance changes to show\. The feed keeps a change/),
	).toBeVisible({
		timeout: 15_000,
	});
	// Someone else's change, which the next poll brings.
	await control('add', {
		action: 'grant_added',
		object_type: 'grant',
		object_id: 'table:db1$t',
		actor: 'user:bob',
	});
	await expect(page.getByText('grant added')).toBeVisible({ timeout: 15_000 });
	await expect(page.getByText('table:db1$t')).toBeVisible();
});

test('a refused feed says the catalog’s reason and is not asked again', async ({ page }) => {
	await page.clock.install();
	const polls: string[] = [];
	page.on('request', (req) => {
		if (req.url().includes('/management/v1/events?since=')) polls.push(req.url());
	});
	await control('mode', { mode: 'forbidden' });
	await page.goto('/admin/events');
	await expect(page.getByText(/Feed unavailable/)).toHaveText(
		'Feed unavailable: HTTP 403: not authorized',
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
	await expect(page.getByText(/^No governance changes to show\./)).toBeVisible({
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

test('an event that drifted from the contract is shown as unreadable, and the feed keeps ticking', async ({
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
								occurred_at: '2026-07-23T10:30:00Z',
								action: 'grant_added',
								object_type: 'grant',
								object_id: 'table:db1$t',
								actor: 'user:bob',
								extra: {},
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
	await expect(page.getByTestId('control-event-unreadable')).toContainText(
		'An event the console could not read',
	);
	await expect(page.getByTestId('control-feed-failure')).toHaveCount(0);
	// The unreadable event does not stop the feed.
	await expect(page.getByText('grant added')).toBeVisible({ timeout: 15_000 });
	await expect(page.getByTestId('control-event-unreadable')).toHaveCount(1);
});

test('a refused event is listed with its reason and age, and a retry takes it off the list or says why not', async ({
	page,
}) => {
	const refused = (id: string, hoursAgo: number) => ({
		event_id: id,
		topic: 'catalog.control.v1',
		type: 'grant_added',
		subject: 'table:db1$t',
		refusal: `the stream refused ${id}`,
		owed_at: '2026-07-23T08:00:00Z',
		refused_at: new Date(Date.now() - hoursAgo * 3_600_000).toISOString(),
	});
	const list = '/management/v1/events-owed/refused?limit=50';
	const seed = (routes: Record<string, unknown>) => control('seed', { routes });
	await seed({
		[`GET ${list}`]: { events: [refused('evt-a', 3), refused('evt-b', 2)], next: 2 },
		[`GET ${list}&after=2`]: { events: [refused('evt-c', 1)], next: null },
		'POST /management/v1/events-owed/evt-a/retry': { event_id: 'evt-a', state: 'owed' },
		'POST /management/v1/events-owed/evt-c/retry': {
			status: 404,
			body: { detail: "no refused event has the id 'evt-c'" },
		},
	});
	await page.goto('/admin/events');
	const section = page.getByRole('region', { name: 'Refused by the bus' });
	const row = (id: string) => section.getByRole('row').filter({ hasText: `refused ${id}` });
	await expect(row('evt-a')).toContainText('3h ago');
	await section.getByRole('button', { name: 'Load more' }).click();
	await expect(row('evt-c')).toContainText('1h ago');

	await row('evt-c').getByRole('button', { name: 'Retry' }).click();
	await expect(section.getByRole('alert')).toContainText("no refused event has the id 'evt-c'");

	// Sets what the list answers after the retry, while the retry is under way.
	await page.route('**/management/v1/events-owed/evt-a/retry', async (route) => {
		await seed({ [`GET ${list}`]: { events: [refused('evt-b', 2)], next: 2 } });
		await route.continue();
	});
	await row('evt-a').getByRole('button', { name: 'Retry' }).click();
	await expect(section.getByRole('status')).toContainText('Asked for again');
	await expect(row('evt-a')).toHaveCount(0);
	await expect(row('evt-b')).toBeVisible();
	await expect(row('evt-c')).toBeVisible();
});
