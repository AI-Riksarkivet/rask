import { expect, test, type Locator, type Page } from '@playwright/test';
import { contrastRatios } from '../contrast';
import { ME_MEMBER, signIn, TOKEN } from '../session';
import { seed as seedFor } from '../mock-client';

// Home (#901): the wordmark alone, what needs the reader's attention, and the tables they recently
// changed, each commit naming who made it; then the same page and the project's Tables list walked in
// the light theme at 1440 px and by keyboard alone.

const WAREHOUSE = {
	id: 'acme-wh',
	project: 'acme',
	bucket: 'acme-bucket',
	root_uri: 's3://acme-bucket',
	status: 'active',
	created_at: '2026-07-01T00:00:00Z',
};

const DAY = 86_400_000;

/** A commit the feed announces: `operation` on `table` by `author`, at `at`. */
const commit = (seq: number, table: string, author: string, operation: string, at: string) => ({
	seq,
	event: {
		id: `e${seq}`,
		type: 'io.openlineage.run',
		time: at,
		data: {
			eventType: 'COMPLETE',
			run: { facets: { rask_lance: { operation }, rask_author: { sub: author } } },
			job: { namespace: 'pipelines', name: 'ingest' },
			outputs: [{ name: table }],
		},
	},
});

let token: string;

const seed = (page: Page, routes: Record<string, unknown>): Promise<void> =>
	seedFor(page, token, routes);

/** The reader `bob`, a member of `acme`, whose catalog answers every summary Home reads. */
async function seedHome(page: Page): Promise<void> {
	const pages = 'acme-wh%24raw%24pages';
	const notes = 'acme-wh%24raw%24notes';
	await seed(page, {
		'GET /management/v1/me': { ...ME_MEMBER, projects: [{ project: 'acme', role: 'member' }] },
		'GET /management/v1/projects': {
			projects: [{ project: 'acme', warehouses: [{ id: 'acme-wh' }] }],
		},
		'GET /management/v1/warehouses': { warehouses: [WAREHOUSE] },
		'GET /management/v1/projects/acme': {
			project: 'acme',
			warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
			admins: [],
		},
		// Newest first is the console's order; the feed serves oldest first.
		'GET /management/v1/commit-events?limit=500': {
			events: [
				commit(1, 'acme-wh$raw$notes', 'dex~b2', 'create_table', '2026-12-10T09:00:00Z'),
				commit(2, 'acme-wh$raw$pages', 'dex~a1', 'insert', '2026-12-12T09:00:00Z'),
			],
			cursor: 2,
			reset: false,
		},
		'POST /management/v1/principals/names': {
			names: [
				{ key: 'dex~a1', display_name: 'Ada Lind', email: null },
				{ key: 'dex~b2', display_name: 'Bo Ek', email: null },
			],
			complete: true,
		},
		'GET /management/v1/maintenance/due?limit=100': {
			tables: [
				{
					table: 'acme-wh$raw$pages',
					uuid: 'u1',
					version: 3,
					evaluated_at: '2026-12-12T08:00:00Z',
				},
				{
					table: 'acme-wh$raw$notes',
					uuid: 'u2',
					version: 1,
					evaluated_at: '2026-12-12T08:00:00Z',
				},
			],
			page_token: null,
		},
		[`GET /management/v1/table/${pages}/tasks`]: {
			trash: [],
			maintenance: {
				attempted_at: '2026-12-12T07:00:00Z',
				outcome: 'failed',
				summary: 'compaction failed',
				consecutive_failures: 2,
			},
		},
		[`GET /management/v1/table/${notes}/tasks`]: {
			trash: [],
			maintenance: {
				attempted_at: '2026-12-12T07:00:00Z',
				outcome: 'ok',
				summary: 'compacted',
				consecutive_failures: 0,
			},
		},
		'GET /management/v1/warehouses/acme-wh/trash': {
			objects: [
				{
					kind: 'table',
					id: 'acme-wh$raw$old',
					uuid: 'u3',
					location: 's3://acme-bucket/raw/old',
					dropped_by: 'dex~a1',
					dropped_at: new Date(Date.now() - 5 * DAY).toISOString(),
					expires_at: new Date(Date.now() + 2 * DAY).toISOString(),
				},
				{
					kind: 'table',
					id: 'acme-wh$raw$older',
					uuid: 'u4',
					location: 's3://acme-bucket/raw/older',
					dropped_by: 'dex~a1',
					dropped_at: new Date(Date.now() - DAY).toISOString(),
					expires_at: new Date(Date.now() + 20 * DAY).toISOString(),
				},
			],
			page_token: null,
		},
		// The bus's refusals are an estate admin's: this reader is refused, and Home says so.
		'GET /management/v1/events-owed/refused?limit=50': {
			status: 403,
			body: { detail: 'can_observe_events required' },
		},
		'GET /v1/table': { tables: ['acme-wh$raw$notes', 'acme-wh$raw$pages'] },
	});
}

test.beforeEach(async ({ context }, testInfo) => {
	token = `${TOKEN.member}:${testInfo.testId}`;
	await signIn(context, { token });
});

test('Home carries the wordmark alone, what needs attention, and the recently changed tables naming who changed them', async ({
	page,
}) => {
	await seedHome(page);
	await page.goto('/');
	const main = page.locator('#main-content');
	await expect(main.getByText(/LA\s*GOM/).first()).toBeVisible();
	await expect(main).not.toContainText('The governed lakehouse');

	const attention = page.getByTestId('needs-attention');
	await expect(attention.getByTestId('attention-due')).toContainText(
		'2 tables you maintain are due a compaction or index update.',
	);
	await expect(attention.getByTestId('attention-failed')).toContainText(
		'1 of your 2 recently changed tables failed its last pass: acme-wh › raw › pages.',
	);
	await expect(attention.getByTestId('attention-trash')).toContainText(
		'1 dropped object can be restored for less than 7 more days.',
	);
	// A summary the reader may not read is said, never left out.
	await expect(attention.getByTestId('attention-refused')).toContainText(
		'Only an estate admin may read the events the bus refused.',
	);

	const recent = page.getByTestId('recent-tables');
	const pages = recent.getByRole('row').filter({ hasText: 'acme-wh › raw › pages' });
	await expect(pages).toContainText('insert');
	await expect(pages).toContainText('Ada Lind');
	await expect(recent.getByRole('row').filter({ hasText: 'notes' })).toContainText('Bo Ek');
	await expect(recent.getByRole('link', { name: 'acme-wh › raw › pages' })).toHaveAttribute(
		'href',
		'/projects/acme/tables/acme-wh%24raw%24pages',
	);
	// The newest change is listed first.
	await expect(recent.getByRole('row').nth(1)).toContainText('pages');
});

/** Every element under `scope` that holds body text of its own (a text node of its own, on screen): not a label,
 *  so not a heading, a field's label, a button, a table head, a badge or a chip, nothing set in uppercase, nothing
 *  visually hidden. Each is marked `data-body-text` for the contrast check, and answered with its text and size. */
async function bodyText(page: Page, scope: string): Promise<{ text: string; size: number }[]> {
	return page.$$eval(`${scope} *`, (elements) => {
		const LABELS =
			'h1, h2, h3, h4, h5, h6, label, button, th, [data-slot="badge"], [data-slot^="chip"], .sr-only, [aria-hidden="true"], svg';
		const found: { text: string; size: number }[] = [];
		for (const el of elements as HTMLElement[]) {
			el.removeAttribute('data-body-text');
			const own = [...el.childNodes].some(
				(node) => node.nodeType === Node.TEXT_NODE && (node.textContent ?? '').trim() !== '',
			);
			if (!own || el.closest(LABELS) !== null || el.getClientRects().length === 0) continue;
			const style = getComputedStyle(el);
			if (style.textTransform === 'uppercase' || style.visibility === 'hidden') continue;
			el.setAttribute('data-body-text', '');
			found.push({ text: el.innerText.trim().slice(0, 40), size: parseFloat(style.fontSize) });
		}
		return found;
	});
}

for (const mode of ['light', 'dark'] as const)
	test(`in the ${mode} theme at 1440 px, Home and the Tables list fill the width with body text of 13 px or more that clears AA`, async ({
		page,
	}) => {
		await page.setViewportSize({ width: 1440, height: 900 });
		await seedHome(page);
		for (const [path, ready] of [
			['/', page.getByText('Ada Lind').first()],
			['/projects/acme?tab=tables', page.getByRole('link', { name: 'pages', exact: true })],
		] as const) {
			await page.goto(path);
			await expect(ready).toBeVisible();
			await page.addStyleTag({ content: '* { transition: none !important; }' });
			await page.evaluate(
				(dark) => document.documentElement.classList.toggle('dark', dark),
				mode === 'dark',
			);
			const content = await page.locator('#main-content > *').first().boundingBox();
			// The sidebar takes its column; the content takes the rest, with no narrow cap.
			expect(content?.width ?? 0, `content width on ${path}`).toBeGreaterThan(1000);
			const body = await bodyText(page, '#main-content');
			expect(body.length, `body text found on ${path}`).toBeGreaterThan(3);
			for (const { text, size } of body)
				expect(size, `"${text}" on ${path} (${mode})`).toBeGreaterThanOrEqual(13);
			for (const { text, ratio } of await contrastRatios(page, '#main-content [data-body-text]'))
				expect(ratio, `"${text}" on ${path} (${mode})`).toBeGreaterThanOrEqual(4.5);
		}
	});

/** Press Tab until `target` has the focus, at most `max` times. */
async function tabTo(page: Page, target: Locator, max = 80): Promise<void> {
	for (let i = 0; i < max; i += 1) {
		await page.keyboard.press('Tab');
		if (await target.evaluate((el) => el === document.activeElement)) return;
	}
	throw new Error('the focus never reached the target');
}

test('a summary whose first page was full says it counts at least that page, never the page as the total', async ({
	page,
}) => {
	await seedHome(page);
	const due = (i: number) => ({
		table: `acme-wh$raw$t${i}`,
		uuid: `d${i}`,
		version: 1,
		evaluated_at: '2026-12-12T08:00:00Z',
	});
	const refused = (i: number) => ({ event_id: `r${i}`, refused_at: '2026-12-12T08:00:00Z' });
	await seed(page, {
		'GET /management/v1/maintenance/due?limit=100': {
			tables: Array.from({ length: 100 }, (_, i) => due(i)),
			page_token: 'next-page',
		},
		'GET /management/v1/events-owed/refused?limit=50': {
			events: Array.from({ length: 50 }, (_, i) => refused(i)),
			next: 50,
		},
	});
	await page.goto('/');
	const attention = page.getByTestId('needs-attention');
	const dueItem = attention.getByTestId('attention-due');
	await expect(dueItem.getByRole('heading')).toHaveText(/Maintenance due\s*100\+/);
	await expect(dueItem).toContainText('100 or more tables you maintain are due');
	const refusedItem = attention.getByTestId('attention-refused');
	await expect(refusedItem.getByRole('heading')).toHaveText(/\s50\+$/);
	await expect(refusedItem).toContainText('The bus refused 50 or more events');
});

test('a table whose newest change ended it is not asked for its last pass, and is named without a link', async ({
	page,
}) => {
	await seedHome(page);
	await seed(page, {
		'GET /management/v1/commit-events?limit=500': {
			events: [
				commit(1, 'acme-wh$raw$notes', 'dex~b2', 'create_table', '2026-12-10T09:00:00Z'),
				commit(2, 'acme-wh$raw$gone', 'dex~a1', 'insert', '2026-12-11T09:00:00Z'),
				commit(3, 'acme-wh$raw$pages', 'dex~a1', 'insert', '2026-12-12T09:00:00Z'),
				commit(4, 'acme-wh$raw$gone', 'dex~a1', 'drop_table', '2026-12-13T09:00:00Z'),
			],
			cursor: 4,
			reset: false,
		},
	});
	const asked: string[] = [];
	page.on('request', (r) => asked.push(new URL(r.url()).pathname));
	await page.goto('/');
	await expect(page.getByTestId('attention-failed')).toContainText(
		'1 of your 2 recently changed tables failed its last pass: acme-wh › raw › pages.',
	);
	await expect(page.getByTestId('attention-failed')).not.toContainText('could not be read');
	const gone = page
		.getByTestId('recent-tables')
		.getByRole('row')
		.filter({ hasText: 'acme-wh › raw › gone' });
	await expect(gone).toContainText('drop table');
	await expect(gone.getByRole('link')).toHaveCount(0);
	expect(asked.filter((path) => path.includes('acme-wh%24raw%24gone'))).toEqual([]);
});

test('Home and the Tables list are walked by keyboard alone', async ({ page }) => {
	await seedHome(page);
	await page.goto('/');
	const project = page
		.getByTestId('home-projects')
		.getByRole('link', { name: 'acme', exact: true });
	await expect(project).toBeVisible();
	await tabTo(page, project);
	await page.keyboard.press('Enter');
	await expect(page).toHaveURL(/\/projects\/acme$/);

	await page.goto('/projects/acme?tab=tables');
	const pagesLink = page.getByRole('link', { name: 'pages', exact: true });
	await expect(pagesLink).toBeVisible();
	// The table head sorts from the keyboard: Enter on it reverses the names.
	const head = page.getByRole('button', { name: 'table', exact: true });
	await tabTo(page, head);
	await page.keyboard.press('Enter');
	await page.keyboard.press('Enter');
	await expect(page.locator('tbody tr').first()).toContainText('pages');
	// A row's table link opens it.
	await tabTo(page, pagesLink);
	await page.keyboard.press('Enter');
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/acme-wh%24raw%24pages$/);
});
