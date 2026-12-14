import { expect, test } from '@playwright/test';
import { mockMe, signIn } from './session';
import { MOCK_CATALOG } from './ports';

// The live control-plane activity feed (`query.live`). The generator polls the mock catalog
// (mock-catalog.ts) from the browser, and the spec drives it by POSTing to the mock's __mock/* endpoints —
// a governance mutation elsewhere == an event appearing on the feed. Proves the UI wiring end to end; the
// real mutation → bus → /management/v1/events pipeline is proven separately by the live lane tests/e2e-py/test_events_are_correct.py.

// Serial: all three tests share the ONE mock-catalog instance (module-level events + mode), so they must
// not run in parallel — else the 403 test's `mode:forbidden` leaks into the OK tests (fullyParallel is on).
test.describe.configure({ mode: 'serial' });
test.use({ timezoneId: 'UTC' });

const MOCK = MOCK_CATALOG;
const control = (path: string, body?: unknown) =>
	fetch(`${MOCK}/__mock/${path}`, {
		method: 'POST',
		headers: { 'content-type': 'application/json' },
		body: body ? JSON.stringify(body) : undefined,
	});

test.beforeEach(async ({ context, page }) => {
	await signIn(context); // auth-ON server: the login-first gate redirects signed-out page loads
	await mockMe(page); // estate-admin identity: the admin layout door opens
	await control('reset');
});

test('renders recent control-plane events on load', async ({ page }) => {
	await control('add', {
		action: 'warehouse_deactivated',
		object_type: 'warehouse',
		object_id: 'warehouse:acme',
		actor: 'user:alice',
	});
	// A grant names its object by name, with the rung and the subject it went to.
	await control('add', {
		action: 'grant_revoked',
		object_type: 'grant',
		object_id: 'table:8078bcbc-3d91-4c5e-9d0a-7f1e2b3c4d5e',
		object_name: 'annotations$acme$wb97-readback_261dba063a58',
		actor: 'user:dex~08a8684b-db88-4b73-90a9-3cd1661f5466',
		// A service account's key as the store holds it: its `:` percent-encoded.
		extra: {
			relation: 'reader',
			subject: 'user:kubernetes~system%3Aserviceaccount%3Adefault%3Arask-sa-maintenance',
		},
	});
	await page.setViewportSize({ width: 1440, height: 900 });
	await page.goto('/admin/events');
	await expect(page.getByText('warehouse deactivated')).toBeVisible({ timeout: 15_000 });
	await expect(page.getByText('warehouse:acme')).toBeVisible();
	const grant = page.locator('li', { hasText: 'grant revoked' });
	await expect(grant).not.toContainText('8078bcbc');
	// Each principal by its name (a ServiceAccount's own), with its key behind the copy control.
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
	// How each piece is drawn: the lines its text takes, and whether it is cut short. The joining
	// words keep their width, and the object and a typical key are whole at this width.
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
	// The full local date and time, with the zone it is read in (this spec's browser runs in UTC).
	await expect(grant.locator('time')).toHaveText('2026-07-23 10:30:00 UTC');
	// A hard load of this page renders the rail's groups open WITH their rows, as every other page does.
	const rail = page.locator('[data-slot="sidebar"]');
	for (const row of ['Users & roles', 'Events', 'Workbench']) {
		await expect(rail.getByRole('link', { name: row, exact: true })).toBeVisible();
	}
});

test('live-updates when a governance mutation happens elsewhere', async ({ page }) => {
	await page.goto('/admin/events');
	// The feed is the catalog's memory since it started, and an empty one says so.
	await expect(page.getByText('No changes since this catalog started.')).toBeVisible({
		timeout: 15_000,
	});
	// simulate a grant in a "second context": the query.live generator's next poll picks it up and yields.
	await control('add', {
		action: 'grant_added',
		object_type: 'grant',
		object_id: 'table:db1$t',
		actor: 'user:bob',
	});
	await expect(page.getByText('grant added')).toBeVisible({ timeout: 15_000 });
	await expect(page.getByText('table:db1$t')).toBeVisible();
});

test('a non-admin (403) sees a terminal error, not a hammering reconnect', async ({ page }) => {
	await control('mode', { mode: 'forbidden' });
	await page.goto('/admin/events');
	// The catalog's own reason, with its status, never a sentence of the console's in its place.
	await expect(page.getByText(/Feed unavailable/)).toHaveText(
		'Feed unavailable: HTTP 403: not authorized',
		{ timeout: 15_000 },
	);
});

test('the events page and the pages before it share ONE poll of the control feed', async ({
	page,
}) => {
	// The warehouses list re-reads on the control cursor, so visiting it opens the feed; the events
	// page then renders the same feed rather than polling it a second time.
	await page.goto('/projects/acme?tab=warehouses');
	await expect(page.getByRole('heading', { name: 'Warehouses', level: 2 })).toBeVisible();
	await page
		.getByRole('navigation', { name: 'Pages' })
		.getByRole('link', { name: 'Events', exact: true })
		.click();
	await expect(page.getByText('No changes since this catalog started.')).toBeVisible({
		timeout: 15_000,
	});
	const polls: number[] = [];
	page.on('request', (req) => {
		if (req.url().includes('/management/v1/events?since=')) polls.push(Date.now());
	});
	// Two poll intervals (5 s each) and a little: one poller asks two or three times in it.
	await page.waitForTimeout(10_500);
	expect(
		polls.length,
		`polls at ${polls.map((t) => t - (polls[0] ?? 0)).join(', ')} ms`,
	).toBeLessThanOrEqual(3);
});

test('an event that drifted from the contract is shown as unreadable, and the feed keeps ticking', async ({
	page,
}) => {
	// The catalog's answers for this test alone: first a page whose one event has no fields, then,
	// from that cursor on, a well-formed one.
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
	// The next poll reads on from the cursor the drifted page gave.
	await expect(page.getByText('grant added')).toBeVisible({ timeout: 15_000 });
	await expect(page.getByTestId('control-event-unreadable')).toHaveCount(1);
});
