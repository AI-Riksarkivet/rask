import { mkdir, writeFile } from 'node:fs/promises';
import { expect, test, type Locator, type Page } from '@playwright/test';
import { peopleOn } from '../access-page';
import { MOCK_CATALOG } from '../admin/ports';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { ANSWERS, ROWS } from './answers';
import {
	ALICE,
	CAPTIONS,
	CAROL,
	EVENTS,
	LABELLED,
	LABELS,
	NOW,
	PEOPLE,
	PROJECT,
	TABLES,
	TRANSCRIPTS,
	WAREHOUSE,
	type TableName,
} from './story';

// Takes the documentation's pictures of the console: `make docs-pictures`. It is no test, and the suite does not run it.
// A picture is written only once its page shows what it must, so a page that is broken fails the command by its name and
// leaves the picture as it was.

const FOLDER = new URL('../../../../docs/assets/console/', import.meta.url);
/** WebP's quality, from 0 to 100. */
const QUALITY = 90;

/** The tables whose rows a picture shows. */
const PREVIEWED = Object.keys(ROWS).map((name) => TABLES[name as TableName].id);

/** What is answered from the rest of the state that `openEstate` sets, so that `ANSWERS` need not hold it. */
const ANSWERED_ELSEWHERE = [
	/^GET \/management\/v1\/me$/,
	new RegExp(`^POST /v1/table/(${PREVIEWED.map(encodeURIComponent).join('|')})/query$`),
	/^GET \/management\/v1\/events$/,
	/^POST \/management\/v1\/principals\/names$/,
	/^POST \/management\/v1\/access\/my-permissions$/,
	/^POST \/management\/v1\/\w+\/[^/]+\/access\/my-permissions$/,
	/^POST \/management\/v1\/table\/[^/]+\/labels\/describe$/,
	/^GET \/management\/v1\/projects\/[^/]+\/labels(\/objects)?$/,
];

const API = '/api/catalog';
const tablePath = (name: TableName, tab?: string): string =>
	`/projects/${PROJECT}/tables/${encodeURIComponent(TABLES[name].id)}${tab ? `?tab=${tab}` : ''}`;

/** Signs Alice in to an estate that holds the story, and returns what went wrong since, for the check before a picture. */
async function openEstate(page: Page, name: string): Promise<string[]> {
	const bearer = `${TOKEN.admin}:pictures:${name}`;
	const tell = async (door: string, body: object): Promise<void> => {
		const res = await page.request.post(`${MOCK_CATALOG}/__mock/${door}`, {
			data: { bearer, ...body },
		});
		expect(res.ok(), `the mock catalog took ${door}: ${await res.text()}`).toBe(true);
	};
	await tell('reset', {});
	await tell('seed', { routes: ANSWERS });
	await tell('names', {
		names: Object.fromEntries(
			Object.entries(PEOPLE).map(([key, name]) => [key, { display_name: name, email: null }]),
		),
	});
	await tell('labels', {
		definitions: LABELS.map((label) => ({ project: PROJECT, ...label })),
		objects: Object.values(TABLES).map(({ id, uuid, labels }) => ({
			kind: 'table',
			id,
			uuid,
			project: PROJECT,
			labels,
			attachments: Object.fromEntries(Object.keys(labels).map((label) => [label, LABELLED])),
		})),
		warehouses: { [WAREHOUSE]: PROJECT },
	});
	for (const event of EVENTS) await tell('add', event);

	const wrong: string[] = [];
	page.on('pageerror', (error) => wrong.push(`the page threw ${error.message}`));
	page.on('response', (res) => {
		const url = new URL(res.url());
		if (res.status() >= 400)
			wrong.push(`${res.request().method()} ${url.pathname}${url.search} answered ${res.status()}`);
	});
	// The mock answers some doors by itself, and a picture must not show what the story does not say.
	page.on('request', (req) => {
		const { pathname, search } = new URL(req.url());
		if (!pathname.startsWith(`${API}/`)) return;
		const door = `${req.method()} ${pathname.slice(API.length)}`;
		if (door in ANSWERS || `${door}${search}` in ANSWERS) return;
		if (!ANSWERED_ELSEWHERE.some((other) => other.test(door)))
			wrong.push(`the story has no answer for ${door}${search}`);
	});
	await signIn(page.context(), { token: bearer, origin: test.info().project.use.baseURL! });
	await page.route(`**${API}/management/v1/me`, (route) =>
		route.fulfill({
			json: { ...ME_ADMIN, sub: ALICE, projects: [{ project: PROJECT, role: 'admin' }] },
		}),
	);
	for (const [name, rows] of Object.entries(ROWS))
		await page.route(
			`**${API}/v1/table/${encodeURIComponent(TABLES[name as TableName].id)}/query`,
			(route) => route.fulfill({ contentType: 'application/vnd.apache.arrow.file', body: rows }),
		);
	await page.clock.setFixedTime(NOW);
	return wrong;
}

/** Writes the picture once two in a row are the same, so that nothing on the page still moves. */
async function takePicture(page: Page, name: string): Promise<void> {
	await page.mouse.move(0, 0);
	await page.evaluate(async () => {
		if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
		await document.fonts.ready;
	});
	const cdp = await page.context().newCDPSession(page);
	// A session of its own does not know the page's scale, and would take the picture at one pixel to the point.
	await cdp.send('Emulation.setDeviceMetricsOverride', {
		...page.viewportSize()!,
		deviceScaleFactor: await page.evaluate(() => devicePixelRatio),
		mobile: false,
	});
	const shoot = async (): Promise<string> =>
		(await cdp.send('Page.captureScreenshot', { format: 'webp', quality: QUALITY })).data;
	let last = '';
	let data = await shoot();
	await expect(async () => {
		last = data;
		data = await shoot();
		expect(data === last, `the page ${name} stands still`).toBe(true);
	}).toPass({ timeout: 10_000, intervals: [300] });
	await mkdir(FOLDER, { recursive: true });
	await writeFile(new URL(`${name}.webp`, FOLDER), Buffer.from(data, 'base64'));
}

/** Moves a divider of the workbench by whole percents. The dock takes the focus back for a moment after a split, and a key
 *  pressed then is lost, so it presses until the divider is there. */
async function move(divider: Locator, percents: number): Promise<void> {
	const share = async (): Promise<number> => Number(await divider.getAttribute('aria-valuenow'));
	const wanted = (await share()) + percents;
	await expect(async () => {
		const left = wanted - (await share());
		if (left !== 0) await divider.press(left < 0 ? 'ArrowLeft' : 'ArrowRight');
		expect(await share()).toBe(wanted);
	}).toPass({ intervals: [50] });
}

type Picture = {
	name: string;
	path: string;
	/** The window's height, for a page whose content does not fit the usual one. */
	height?: number;
	/** Does what a reader does to see it, and checks what only the right content shows. */
	shows: (page: Page, main: Locator) => Promise<void>;
};

const PICTURES: readonly Picture[] = [
	{
		name: 'home',
		path: '/',
		shows: async (page) => {
			await expect(page.getByTestId('needs-attention').getByRole('listitem')).toHaveCount(2);
			await expect(page.getByTestId('recent-tables').getByRole('listitem')).toHaveCount(5);
			await expect(page.getByTestId('home-projects')).toContainText('1 warehouse, 5 tables');
		},
	},
	{
		name: 'project',
		path: `/projects/${PROJECT}`,
		shows: async (page, main) => {
			await expect(main).toContainText('1 warehouse, 5 tables. Run by Alice.');
			await expect(
				main.getByRole('list', { name: 'Tables by namespace' }).getByRole('link'),
			).toHaveCount(3);
			await expect(main.getByRole('list', { name: 'Latest changes' })).toContainText('embeddings');
			await expect(page.getByTestId('project-labels-fact')).toHaveText(
				'licence, personal-data, stage',
			);
		},
	},
	{
		name: 'table',
		path: tablePath('recordings'),
		// The labels and the data contract stand below the schema and the maintenance.
		height: 1310,
		shows: async (page, main) => {
			await expect(main.getByText('Classified as pii')).toBeVisible();
			await expect(page.getByTestId('table-stats')).toContainText('1,260');
			await expect(page.getByTestId('table-contract')).toContainText('1.0.0');
			await expect(main.getByText('personal-data')).toBeVisible();
			await expect(page.getByRole('treeitem', { name: 'recordings' })).toBeVisible();
		},
	},
	{
		name: 'preview',
		path: tablePath('captions', 'preview'),
		shows: async (_page, main) => {
			await expect(main.getByRole('cell', { name: CAPTIONS[0]![0] })).toBeVisible();
		},
	},
	{
		name: 'versions',
		path: tablePath('transcripts', 'versions'),
		shows: async (page) => {
			await expect(page.getByTestId('version-list').getByRole('option')).toHaveCount(5);
			await expect(page.getByTestId('version-list')).toContainText('reviewed');
			await expect(page.getByTestId('made-from')).toContainText('recordings');
		},
	},
	{
		name: 'lineage',
		path: tablePath('embeddings', 'lineage'),
		shows: async (page) => {
			const graph = page.getByTestId('lineage-graph');
			await page.getByRole('radio', { name: '2 steps' }).click();
			await expect(graph.locator('[data-slot="lineage-table"]')).toHaveCount(5);
			await expect(graph.locator('[data-slot="lineage-job"]')).toHaveCount(3);
		},
	},
	{
		name: 'access',
		path: tablePath('recordings', 'access'),
		shows: async (page) => {
			const people = peopleOn(page, 'table');
			await expect(people.locator('tr[data-key]')).toHaveCount(5);
			await people.locator(`tr[data-key="${CAROL}"]`).click();
			await expect(page.getByTestId('access-path')).toContainText('audio-team');
		},
	},
	{
		name: 'connect',
		path: tablePath('captions', 'connect'),
		shows: async (page) => {
			await expect(page.getByTestId('connect-pylance')).toContainText(
				'table_id=["media", "images", "captions"]',
			);
		},
	},
	{
		name: 'workbench',
		path: `/workbench?table=${encodeURIComponent(TABLES.transcripts.id)}`,
		shows: async (page) => {
			const panel = (title: string) =>
				page.getByRole('tabpanel', { name: new RegExp(`^${title}`) });
			// Three columns, as a reader arranges them who wants the whole lineage on view.
			await page.getByRole('button', { name: 'Toggle Sidebar' }).first().click();
			await page.getByRole('tab', { name: /^Lineage/ }).click();
			await page.keyboard.press('Control+ArrowUp');
			await expect(page.getByRole('tablist')).toHaveCount(2);
			await page.keyboard.press('Alt+ArrowRight');
			await expect(page.getByRole('tablist')).toHaveCount(3);
			const dividers = page.getByRole('separator', { name: /^Resize pane/ });
			await move(dividers.nth(0), -10);
			await move(dividers.nth(1), 5);
			await expect(panel('Rows').getByRole('cell', { name: TRANSCRIPTS[0]![0] })).toBeVisible();
			await expect(panel('Versions').getByTestId('made-from')).toContainText('recordings');
			await expect(panel('Lineage').locator('[data-slot="lineage-table"]')).toHaveCount(3);
		},
	},
	{
		name: 'events',
		path: '/admin/events',
		// Room for all four days.
		height: 1040,
		shows: async (_page, main) => {
			await expect(main.locator('[data-slot="change-line"]')).toHaveCount(10);
		},
	},
];

for (const { name, path, height, shows } of PICTURES)
	test(name, async ({ page }) => {
		if (height !== undefined) await page.setViewportSize({ width: 1440, height });
		const wrong = await openEstate(page, name);
		await page.goto(path);
		await shows(page, page.getByRole('main')).catch((error: unknown) => {
			throw new Error([`${name} does not show its content`, ...wrong].join('\n'), { cause: error });
		});
		await page.waitForLoadState('networkidle');
		for (const sign of ['[data-slot="spinner"]', '[data-testid="read-failed"]', '[role="alert"]'])
			await expect(page.locator(sign), `${name} shows no ${sign}`).toHaveCount(0);
		expect(wrong, `what went wrong on ${name}`).toEqual([]);
		await takePicture(page, name);
	});
