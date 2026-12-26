import { expect, test, type Locator, type Page } from '@playwright/test';
import { contrastRatios } from '../contrast';
import { ME_ADMIN, ME_MEMBER, signIn, TOKEN } from '../session';
import { seed as seedFor } from '../mock-client';
import { warehouse } from '../warehouse';

// Home, and Home with a project's list of tables for text size, contrast and use with the keyboard alone.

const WAREHOUSE = warehouse('acme-wh', { bucket: 'acme-bucket' });

const DAY = 86_400_000;

/** An entry of the commit feed. */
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

/** The reader is `bob`, a member of `acme`. */
async function seedHome(page: Page): Promise<void> {
	const pages = 'acme-wh%24raw%24pages';
	const notes = 'acme-wh%24raw%24notes';
	await seed(page, {
		'GET /management/v1/me': { ...ME_MEMBER, projects: [{ project: 'acme', role: 'member' }] },
		'GET /management/v1/projects': {
			projects: [
				{
					project: 'acme',
					warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
					admins: [],
				},
			],
		},
		'GET /management/v1/warehouses': { warehouses: [WAREHOUSE] },
		'GET /management/v1/projects/acme': {
			project: 'acme',
			warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
			admins: [],
		},
		// The feed answers the oldest first.
		'GET /management/v1/commit-events?limit=500': {
			events: [
				commit(1, 'acme-wh$raw$notes', 'dex~b2', 'create_table', '2023-12-10T09:00:00Z'),
				commit(2, 'acme-wh$raw$pages', 'dex~a1', 'insert', '2023-12-12T09:00:00Z'),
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
					evaluated_at: '2023-12-12T08:00:00Z',
				},
				{
					table: 'acme-wh$raw$notes',
					uuid: 'u2',
					version: 1,
					evaluated_at: '2023-12-12T08:00:00Z',
				},
			],
			page_token: null,
		},
		[`GET /management/v1/table/${pages}/tasks`]: {
			trash: [],
			maintenance: {
				attempted_at: '2023-12-12T07:00:00Z',
				outcome: 'failed',
				summary: 'compaction failed',
				consecutive_failures: 2,
			},
		},
		[`GET /management/v1/table/${notes}/tasks`]: {
			trash: [],
			maintenance: {
				attempted_at: '2023-12-12T07:00:00Z',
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
		// Only an estate admin may read these.
		'GET /management/v1/events-owed/refused?limit=50': {
			status: 403,
			body: { detail: 'can_observe_events required' },
		},
		'GET /management/v1/warehouses/acme-wh/statistics': {
			tables: 2,
			namespaces: 1,
			children: [{ namespace: 'acme-wh$raw', tables: 2, namespaces: 0 }],
		},
		'GET /management/v1/tables': { tables: ['acme-wh$raw$notes', 'acme-wh$raw$pages'] },
	});
}

test.beforeEach(async ({ context }, testInfo) => {
	token = `${TOKEN.member}:${testInfo.testId}`;
	await signIn(context, { token });
});

test('Home says what needs attention with the way there, what each project holds, and when each table changed, with no table that is gone', async ({
	page,
}) => {
	await seedHome(page);
	// `gone` was dropped, and the eight that changed after it are no tables to the catalog: this reader may not see them.
	const unseen = Array.from({ length: 8 }, (_, i) => `acme-wh$raw$unseen${i}`);
	await seed(page, {
		'GET /management/v1/commit-events?limit=500': {
			events: [
				commit(1, 'acme-wh$raw$notes', 'dex~b2', 'create_table', '2023-12-10T09:00:00Z'),
				commit(2, 'acme-wh$raw$gone', 'dex~a1', 'insert', '2023-12-11T09:00:00Z'),
				commit(3, 'acme-wh$raw$pages', 'dex~a1', 'insert', '2023-12-12T09:00:00Z'),
				...unseen.map((table, i) =>
					commit(4 + i, table, 'dex~a1', 'insert', '2023-12-13T08:00:00Z'),
				),
				commit(12, 'acme-wh$raw$gone', 'dex~a1', 'drop_table', '2023-12-13T09:00:00Z'),
			],
			cursor: 12,
			reset: false,
		},
		...Object.fromEntries(
			unseen.map((table) => [
				`GET /management/v1/table/${encodeURIComponent(table)}/tasks`,
				{ status: 404, body: { detail: 'not found' } },
			]),
		),
	});
	const asked: string[] = [];
	page.on('request', (req) => asked.push(new URL(req.url()).pathname));
	await page.setViewportSize({ width: 1280, height: 800 });
	await page.goto('/');
	const main = page.locator('#main-content');
	await expect(main.getByText(/LA\s*GOM/).first()).toBeVisible();

	const attention = page.getByTestId('needs-attention');
	await expect(attention.getByRole('listitem')).toHaveText([
		'2 tables are due a compaction or an index update: pages and notes.',
		'The last maintenance failed on pages.',
		'1 dropped object can be restored for less than 7 more days, in acme-wh.',
	]);
	// The refused events are an estate admin's, so nothing asks for them on this reader's behalf.
	expect(asked.filter((path) => path.endsWith('/events-owed/refused'))).toEqual([]);
	await expect(attention.getByRole('link', { name: 'pages' }).first()).toHaveAttribute(
		'href',
		'/projects/acme/tables/acme-wh%24raw%24pages',
	);
	await expect(page.getByTestId('home-projects').getByRole('listitem')).toContainText([
		/acme\s+1 warehouse, 2 tables\s+Changed 13 Dec 2023/,
	]);

	const recent = page.getByTestId('recent-tables');
	const rows = recent.getByRole('listitem');
	await expect(rows).toHaveText([
		/^\s*pages acme-wh › raw\s+Rows added by Ada Lind\s+12 Dec 2023, \d{2}:\d{2}\s*$/,
		/^\s*notes acme-wh › raw\s+Table created by Bo Ek\s+10 Dec 2023, \d{2}:\d{2}\s*$/,
	]);
	// The moment of the change is on view without scrolling sideways.
	const time = await rows.first().locator('time').boundingBox();
	expect(time!.x + time!.width).toBeLessThanOrEqual(1280);
	expect(await main.evaluate((el) => el.scrollWidth - el.clientWidth)).toBe(0);

	// Nothing to do takes one line, which says what was looked at.
	await seed(page, {
		'GET /management/v1/maintenance/due?limit=100': { tables: [], page_token: null },
		'GET /management/v1/table/acme-wh%24raw%24pages/tasks': { trash: [], maintenance: null },
		'GET /management/v1/warehouses/acme-wh/trash': { objects: [], page_token: null },
	});
	await page.reload();
	await expect(attention).toHaveText(
		/^\s*Needs attention\s+Nothing needs your attention\.\s+Looked at: maintenance and the trash\.\s*$/,
	);
});

/** The visible elements under `scope` with a text node of their own. Headings, labels, buttons, badges and uppercase text
 *  are left out. It marks each with `data-body-text`, which the contrast check selects by. */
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
	test(`in the ${mode} theme at 1440 px, Home and the Tables list fill the width with body text of 12 px or more that clears AA`, async ({
		page,
	}) => {
		await page.setViewportSize({ width: 1440, height: 900 });
		await seedHome(page);
		for (const [path, ready, least] of [
			['/', page.getByText('Ada Lind').first(), 1000],
			// The warehouse tree stands beside this one.
			['/projects/acme/tables', page.getByRole('link', { name: 'pages', exact: true }), 850],
		] as const) {
			await page.goto(path);
			await expect(ready).toBeVisible();
			await page.addStyleTag({ content: '* { transition: none !important; }' });
			await page.evaluate(
				(dark) => document.documentElement.classList.toggle('dark', dark),
				mode === 'dark',
			);
			const content = await page.locator('#main-content > *').first().boundingBox();
			// The content uses the width that the frame leaves.
			expect(content?.width ?? 0, `content width on ${path}`).toBeGreaterThan(least);
			const body = await bodyText(page, '#main-content');
			expect(body.length, `body text found on ${path}`).toBeGreaterThan(3);
			for (const { text, size } of body)
				expect(size, `"${text}" on ${path} (${mode})`).toBeGreaterThanOrEqual(12);
			for (const { text, ratio } of await contrastRatios(page, '#main-content [data-body-text]'))
				expect(ratio, `"${text}" on ${path} (${mode})`).toBeGreaterThanOrEqual(4.5);
		}
	});

/** Presses Tab until `target` has the focus, at most `max` times. */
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
		evaluated_at: '2023-12-12T08:00:00Z',
	});
	const refused = (i: number) => ({
		event_id: `r${i}`,
		owed_at: '2023-12-12T07:59:00Z',
		refused_at: '2023-12-12T08:00:00Z',
		refusal: 'the stream refused the message',
		topic: 'control',
	});
	await seed(page, {
		'GET /management/v1/me': ME_ADMIN,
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
	await expect(attention).toContainText('100 or more tables are due a compaction');
	await expect(attention).toContainText('The bus refused 50 or more events');
	await expect(attention.getByRole('link', { name: '50 or more events' })).toHaveAttribute(
		'href',
		'/admin/events#refused',
	);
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

	await page.goto('/projects/acme/tables');
	const pagesLink = page.getByRole('link', { name: 'pages', exact: true });
	await expect(pagesLink).toBeVisible();
	// Enter on the table head reverses the order.
	const head = page.getByRole('button', { name: 'Table', exact: true });
	await tabTo(page, head);
	await page.keyboard.press('Enter');
	await page.keyboard.press('Enter');
	await expect(page.locator('tbody tr').first()).toContainText('pages');
	await tabTo(page, pagesLink);
	await page.keyboard.press('Enter');
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/acme-wh%24raw%24pages$/);
});
