import { readFile } from 'node:fs/promises';
import { expect, test, type Page, type Route } from '@playwright/test';
import {
	Binary,
	Field,
	Float64,
	Int32,
	RecordBatch,
	Schema,
	Struct,
	Table,
	Uint32,
	Uint64,
	Uint8,
	Utf8,
	tableToIPC,
	vectorFromArray,
	type Vector,
} from 'apache-arrow';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';

// A table's Preview tab. It asks the catalog for the first rows, which come as an Arrow IPC file. Here apache-arrow builds
// that file.

const json = (route: Route, body: unknown, status = 200) =>
	route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

const TABLE = 'db1%24t';
const ABSENT = { status: 404, body: { detail: 'none' } };

/** Without `describe` the page shows nothing. Its other reads may answer 404. */
const DETAIL_ROUTES: Record<string, unknown> = {
	[`POST /v1/table/${TABLE}/describe`]: {
		version: 1,
		schema: { fields: [{ name: 'id', type: { type: 'int32' }, nullable: false }] },
	},
	[`POST /v1/table/${TABLE}/stats`]: ABSENT,
	[`POST /v1/table/${TABLE}/tags/list`]: ABSENT,
	[`POST /v1/table/${TABLE}/branches/list`]: ABSENT,
	[`POST /v1/table/${TABLE}/index/list`]: ABSENT,
	[`POST /management/v1/table/${TABLE}/policy/describe`]: {
		kind: 'table',
		id: decodeURIComponent(TABLE),
		set: false,
	},
};

function arrowFixture(): Buffer {
	const table = new Table({
		id: vectorFromArray([1, 2, 3], new Int32()),
		name: vectorFromArray(['alpha', 'beta', 'gamma'], new Utf8()),
		payload: vectorFromArray(
			[new Uint8Array(2048), new Uint8Array(512), new Uint8Array(64)],
			new Binary(),
		),
	});
	return Buffer.from(tableToIPC(table, 'file'));
}

function emptyFixture(): Buffer {
	const table = new Table({ id: vectorFromArray([], new Int32()) });
	return Buffer.from(tableToIPC(table, 'file'));
}

const structOf = (fields: Record<string, Field['type']>) =>
	new Struct(Object.entries(fields).map(([name, type]) => new Field(name, type, true)));

/** A Lance blob column as the catalog answers a query for it: where each row's file is, and its size, in place of the
 *  file's bytes. */
const blobs = (sizes: readonly number[]): Vector =>
	vectorFromArray(
		sizes.map((size, i) => ({
			kind: 0,
			position: 0n,
			size: BigInt(size),
			blob_id: i,
			blob_uri: null,
		})),
		structOf({
			kind: new Uint8(),
			position: new Uint64(),
			size: new Uint64(),
			blob_id: new Uint32(),
			blob_uri: new Utf8(),
		}),
	);

/** A query's answer, with the mark of a blob column on those named in `blobColumns`. */
function answerOf(columns: Record<string, Vector>, blobColumns: readonly string[] = []): Buffer {
	const plain = new Table(columns);
	const mark = new Map([['lance-encoding:blob', 'true']]);
	const schema = new Schema(
		plain.schema.fields.map((field) =>
			blobColumns.includes(field.name) ? field.clone({ metadata: mark }) : field,
		),
	);
	const batches = plain.batches.map((batch) => new RecordBatch(schema, batch.data));
	return Buffer.from(tableToIPC(new Table(schema, batches), 'file'));
}

/** Answers the blobs door with `file`, `size` bytes long in the catalog's words, and returns what is asked of it. */
async function serveFile(
	page: Page,
	file: Buffer,
	size = file.length,
): Promise<{ row: string | null; column: string | null; version: string | null; range: string }[]> {
	const asked: Awaited<ReturnType<typeof serveFile>> = [];
	await page.route('**/api/catalog/management/v1/table/*/blobs?*', (route) => {
		const query = new URL(route.request().url()).searchParams;
		const [row, column, version] = ['row', 'column', 'version'].map((name) => query.get(name));
		const range = route.request().headers()['range'] ?? '';
		asked.push({ row: row ?? null, column: column ?? null, version: version ?? null, range });
		return route.fulfill({
			status: 206,
			contentType: 'application/octet-stream',
			headers: { 'content-range': `bytes 0-${file.length - 1}/${size}` },
			body: file,
		});
	});
	return asked;
}

/** A PNG of one pixel. */
const PIXEL = Buffer.from(
	'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==',
	'base64',
);

/** A WAV file with a second of silence. */
function silence(): Buffer {
	const rate = 8000;
	const header = Buffer.alloc(44);
	header.write('RIFF', 0);
	header.writeUInt32LE(36 + rate, 4);
	header.write('WAVEfmt ', 8);
	header.writeUInt32LE(16, 16);
	header.writeUInt16LE(1, 20);
	header.writeUInt16LE(1, 22);
	header.writeUInt32LE(rate, 24);
	header.writeUInt32LE(rate, 28);
	header.writeUInt16LE(1, 32);
	header.writeUInt16LE(8, 34);
	header.write('data', 36);
	header.writeUInt32LE(rate, 40);
	return Buffer.concat([header, Buffer.alloc(rate, 128)]);
}

let token: string;
let queryBody: Record<string, unknown> | null;
let queryResponse: Buffer;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	queryBody = null;
	queryResponse = arrowFixture();
	await signIn(context, { token });
	await mockMe(page);
	await page.route('**/api/catalog/v1/table/*/query', (route) => {
		queryBody = route.request().postDataJSON() as Record<string, unknown>;
		return route.fulfill({
			status: 200,
			contentType: 'application/vnd.apache.arrow.file',
			body: queryResponse,
		});
	});
	await seed(page, DETAIL_ROUTES);
});

test('the preview tab posts a k-row query and renders the typed grid from real Arrow bytes', async ({
	page,
}) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'preview' }).click();
	// An empty `vector` asks for the first `k` rows. The version is named, because the files of a row are asked for later.
	await expect.poll(() => queryBody).toEqual({ k: 50, vector: {}, version: 1 });
	const section = page.getByRole('region', { name: 'Preview' });
	await expect(section.getByRole('columnheader', { name: /id/ })).toContainText('int32');
	await expect(section.getByRole('columnheader', { name: /name/ })).toContainText('utf8');
	await expect(section.getByRole('cell', { name: 'alpha' })).toBeVisible();
	await expect(section.getByRole('cell', { name: 'gamma' })).toBeVisible();
});

test('a picture stands in its cell, from a binary column and from a blob column, whose files are read as they come on the screen', async ({
	page,
}) => {
	const asked = await serveFile(page, PIXEL);
	let tellOfVersion2 = (): void => undefined;
	const version2 = new Promise<void>((resolve) => (tellOfVersion2 = resolve));
	await page.route('**/api/catalog/management/v1/table/*/history?*', async (route) => {
		await version2;
		await json(route, {
			table: 'db1$t',
			versions: [{ version: 2, timestamp: '2023-11-14T22:15:00+00:00', operation: 'Append' }],
		});
	});
	const ten = Array.from({ length: 10 }, () => PIXEL);
	queryResponse = answerOf(
		{ scan: blobs(ten.map(({ length }) => length)), thumb: vectorFromArray(ten, new Binary()) },
		['scan'],
	);
	await page.goto('/projects/acme/tables/db1%24t?tab=preview');
	const section = page.getByRole('region', { name: 'Preview' });
	const cell = (about: string) =>
		section.getByRole('button', { name: `Open ${about}: PNG picture` });
	for (const column of ['scan', 'thumb'])
		await expect(cell(`${column}, row 1`).locator('img')).toHaveJSProperty('naturalWidth', 1);
	expect(asked[0]).toEqual({ row: '0', column: 'scan', version: '1', range: 'bytes=0-2097151' });

	// In its window the next file is a press away, also once the rows were read again under it, at a newer version. The
	// focus comes back to the cell of the one shown last.
	await cell('scan, row 1').click();
	const opened = page.getByTestId('file-window');
	await expect(opened.getByRole('img', { name: 'The picture of scan, row 1' })).toBeVisible();
	await expect(opened.getByTestId('file-facts')).toHaveText('PNG picture · 70 B · 1 × 1');
	tellOfVersion2();
	await expect.poll(() => asked.at(-1)?.version).toBe('2');
	await page.keyboard.press('ArrowRight');
	await expect(opened.getByRole('img', { name: 'The picture of scan, row 2' })).toBeVisible();
	await page.keyboard.press('Escape');
	await expect(cell('scan, row 2')).toBeFocused();

	// The last row lies below the screen.
	expect(asked.map(({ row }) => row)).not.toContain('9');
	await section.getByRole('row').last().scrollIntoViewIfNeeded();
	await expect(cell('scan, row 10')).toBeVisible();
	expect(asked.map(({ row }) => row)).toContain('9');
});

test('a sound and a film play from the bytes the page has, a large one once it is asked for, and the page’s policy takes media from no other address', async ({
	page,
}) => {
	const film = await readFile(new URL('film.webm', import.meta.url));
	const large = 60 * 1024 ** 2;
	await serveFile(page, film);
	queryResponse = answerOf(
		{
			voice: vectorFromArray([silence(), null], new Binary()),
			film: blobs([film.length, large]),
		},
		['film'],
	);
	await page.goto('/projects/acme/tables/db1%24t?tab=preview');
	const section = page.getByRole('region', { name: 'Preview' });
	const opened = page.getByTestId('file-window');
	for (const { cell, player, facts } of [
		{ cell: 'Open voice, row 1: WAV sound', player: 'audio', facts: 'WAV sound · 7.9 KiB · 0:01' },
		{ cell: 'Open film, row 1: WebM film', player: 'video', facts: '64 × 48 · 0:02' },
	]) {
		const file = section.getByRole('button', { name: cell });
		await expect(file).toBeVisible();
		await file.click();
		const played = () =>
			opened.locator(player).evaluate((element: HTMLMediaElement) => element.currentTime);
		await expect.poll(played).toBeGreaterThan(0);
		await expect(opened.getByTestId('file-facts')).toContainText(facts);
		await page.keyboard.press('Escape');
		await expect(opened).toHaveCount(0);
	}

	const asked = await serveFile(page, film, large);
	await page.reload();
	await section.getByRole('button', { name: 'Open film, row 2: WebM film' }).click();
	await expect(opened).toContainText('This film is 60 MiB.');
	expect(asked.map(({ range }) => range)).toEqual(['bytes=0-2097151', 'bytes=0-2097151']);
	await opened.getByRole('button', { name: 'Play it' }).click();
	await expect.poll(() => asked.at(-1)).toMatchObject({ row: '1', range: `bytes=${film.length}-` });

	const refused = await page.evaluate(
		() =>
			new Promise<string>((resolve) => {
				document.addEventListener('securitypolicyviolation', (event) => {
					resolve(`${event.effectiveDirective} ${event.blockedURI}`);
				});
				const elsewhere = document.createElement('video');
				// Where the policy lets it through, it fails to load, and no violation is told.
				elsewhere.addEventListener('error', () => setTimeout(resolve, 500, 'admitted'));
				elsewhere.src = 'https://media.example/film.webm';
			}),
	);
	expect(refused).toBe('media-src https://media.example/film.webm');
});

test('a value too long for its cell opens in full, and so does its column’s type', async ({
	page,
}) => {
	const note = `${'A sentence of a long note. '.repeat(20)}Its end.`;
	const place = structOf({ lat: new Float64(), lon: new Float64() });
	queryResponse = answerOf({
		note: vectorFromArray([note], new Utf8()),
		place: vectorFromArray([{ lat: 59.33, lon: 18.07 }], place),
	});
	await page.goto('/projects/acme/tables/db1%24t?tab=preview');
	const section = page.getByRole('region', { name: 'Preview' });
	await expect(section.getByRole('cell', { name: '{"lat": 59.33, "lon": 18.07}' })).toBeVisible();
	const long = section.getByRole('button', { name: /^A sentence .*Show all of it$/ });
	await expect(long).not.toContainText('Its end.');
	await long.click();
	const value = page.getByTestId('value-window');
	await expect(value.getByRole('heading', { name: 'note, row 1' })).toBeVisible();
	await expect(value.getByRole('region', { name: 'note, row 1' })).toHaveText(note);
	await page.keyboard.press('Escape');
	await expect(long).toBeFocused();

	await section.getByRole('button', { name: 'struct · 2 fields' }).click();
	const whole = ['struct', '  lat: float64', '  lon: float64'].join('\n');
	expect(await page.getByTestId('whole-type').textContent()).toBe(whole);
});

test('a changed row limit reloads with the new budget', async ({ page }) => {
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'preview' }).click();
	const section = page.getByRole('region', { name: 'Preview' });
	await expect.poll(() => queryBody).toEqual({ k: 50, vector: {}, version: 1 });
	await section.getByLabel('Rows', { exact: true }).fill('5');
	await section.getByRole('button', { name: 'Load', exact: true }).click();
	await expect.poll(() => queryBody).toEqual({ k: 5, vector: {}, version: 1 });
});

test('a table with large rows is read again with the rows that fit, and any other refusal gives the catalog’s reason', async ({
	page,
}) => {
	await page.clock.install();
	const refusal = (detail: string, members: Record<string, unknown> = {}) => ({
		type: 'https://lance.org/problems/invalidinputerror',
		title: 'InvalidInputError',
		status: 400,
		code: 13,
		detail,
		error: detail,
		...members,
	});
	const asked: number[] = [];
	await page.route('**/api/catalog/v1/table/*/query', (route) => {
		const { k } = route.request().postDataJSON() as { k: number };
		asked.push(k);
		if (k === 7) return json(route, refusal('the filter names no column'), 400);
		if (k === 8) return json(route, { detail: 'unavailable' }, 503);
		return k > 3
			? json(route, refusal(`k = ${k} rows are too many`, { rows_that_fit: 3 }), 400)
			: route.fallback();
	});
	await page.goto('/projects/acme/tables/db1%24t?tab=preview');
	const section = page.getByRole('region', { name: 'Preview' });
	await expect(section.getByRole('cell', { name: 'gamma' })).toBeVisible();
	await expect(section.getByTestId('preview-fitted')).toHaveText(
		'This table’s rows are large: only 3 rows fit in one answer.',
	);
	expect(asked).toEqual([50, 3]);

	const limit = section.getByLabel('Rows', { exact: true });
	await limit.fill('7');
	await section.getByRole('button', { name: 'Load', exact: true }).click();
	await expect(section.getByText('the filter names no column')).toBeVisible();
	await expect(section.getByText('did not answer')).toHaveCount(0);
	await limit.fill('8');
	await section.getByRole('button', { name: 'Load', exact: true }).click();
	const failed = section.getByTestId('read-failed');
	await expect(failed).toContainText(
		'The rows could not be read: the catalog is unavailable (HTTP 503).',
	);
	// It stands while the rows are asked for again, so each wait is longer than the one before.
	await page.clock.fastForward('00:02');
	await expect.poll(() => asked).toEqual([50, 3, 7, 8, 8]);
	await page.clock.fastForward('00:02');
	await page.clock.fastForward('00:02');
	await expect.poll(() => asked).toEqual([50, 3, 7, 8, 8, 8]);
	await expect(failed).toBeVisible();
});

test('an empty table states the honest empty message', async ({ page }) => {
	queryResponse = emptyFixture();
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'preview' }).click();
	await expect(
		page.getByText('No rows — the table is empty at its current version.'),
	).toBeVisible();
});

test('a 403 preview renders the reader-denied state (never an empty grid)', async ({ page }) => {
	// Playwright asks the route added last first, so this one replaces the one in `beforeEach`.
	await page.route('**/api/catalog/v1/table/*/query', (route) =>
		json(route, { detail: 'forbidden' }, 403),
	);
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'preview' }).click();
	await expect(
		page.getByText("You don't have read access to this table's data (can_read_data)."),
	).toBeVisible();
});

test('a non-Arrow body surfaces the parse-drift error instead of lying', async ({ page }) => {
	await page.route('**/api/catalog/v1/table/*/query', (route) =>
		route.fulfill({
			status: 200,
			contentType: 'application/vnd.apache.arrow.file',
			body: Buffer.from('this is not arrow'),
		}),
	);
	await page.goto('/projects/acme/tables/db1%24t');
	await page.getByRole('tab', { name: 'preview' }).click();
	await expect(
		page.getByRole('status').filter({ hasText: /preview response is not readable Arrow IPC/ }),
	).toBeVisible();
});

test('a version or tag and a choice of columns are asked of the catalog and kept in the address', async ({
	page,
}) => {
	const field = (name: string, type: string) => ({ name, type: { type }, nullable: true });
	await seed(page, {
		[`POST /v1/table/${TABLE}/describe`]: {
			version: 3,
			schema: { fields: [field('id', 'int32'), field('name', 'utf8'), field('payload', 'binary')] },
		},
		[`POST /v1/table/${TABLE}/tags/list`]: {
			tags: { vetted: { version: 2 }, trial: { version: 5, branch: 'exp' } },
		},
		[`GET /management/v1/table/${TABLE}/history`]: {
			table: 'db1$t',
			versions: [3, 2, 1].map((version) => ({
				version,
				timestamp: `2023-11-14T22:1${version}:00Z`,
				operation: 'Append',
			})),
		},
	});
	await page.route(/\/api\/catalog\/v1\/table\/[^/]+\/describe/, (route) => {
		const asked = route.request().postDataJSON() as { version?: number } | null;
		return asked?.version === 1
			? json(route, { detail: 'the store is slow' }, 503)
			: route.fallback();
	});
	// The door reads main alone, and here it also refuses one column.
	await page.route('**/api/catalog/v1/table/*/query', async (route) => {
		const asked = route.request().postDataJSON() as {
			branch?: string;
			columns?: { column_names: string[] };
		};
		queryBody = asked;
		if (asked.branch) return json(route, { detail: 'query_table reads main only' }, 406);
		if (asked.columns?.column_names.includes('name'))
			return json(route, { detail: 'dex~e2e may not read column name' }, 403);
		return route.fallback();
	});
	await page.goto('/projects/acme/tables/db1%24t?tab=preview');
	const section = page.getByRole('region', { name: 'Preview' });
	await expect(section.getByRole('cell', { name: 'alpha' })).toBeVisible();
	const pick = async (option: string) => {
		await section.getByLabel('Version', { exact: true }).click();
		await page.getByRole('option', { name: option, exact: true }).click();
	};

	await pick('v2 · vetted');
	await expect.poll(() => queryBody).toEqual({ k: 50, vector: {}, version: 2 });
	await section.getByRole('button', { name: 'Columns: all 3' }).click();
	await page.getByRole('checkbox', { name: 'name' }).click();
	const chosen = { k: 50, vector: {}, version: 2, columns: { column_names: ['id', 'payload'] } };
	await expect.poll(() => queryBody).toEqual(chosen);
	await expect(page).toHaveURL(/tab=preview&version=2&column=id&column=payload$/);

	// The address alone brings the same rows back.
	queryBody = null;
	await page.reload();
	await expect.poll(() => queryBody).toEqual(chosen);
	await expect(section.getByRole('cell', { name: 'alpha' })).toBeVisible();

	// A refused column is answered in the catalog's words, with the choice still there to change.
	await section.getByRole('button', { name: 'Columns: 2 of 3' }).click();
	await page.getByRole('checkbox', { name: 'name' }).click();
	await page.getByRole('checkbox', { name: 'id' }).click();
	await expect(section.getByText('dex~e2e may not read column name')).toBeVisible();
	await page.getByRole('button', { name: 'All columns' }).click();
	await page.keyboard.press('Escape');
	await expect(section.getByRole('cell', { name: 'alpha' })).toBeVisible();

	// A tag on a branch is asked for on that branch.
	await pick('v5 @ exp · trial');
	await expect.poll(() => queryBody).toEqual({ k: 50, vector: {}, version: 5, branch: 'exp' });
	await expect(section.getByText('query_table reads main only')).toBeVisible();
	await pick('Latest');
	await expect.poll(() => queryBody).toEqual({ k: 50, vector: {}, version: 3 });
	await expect(page).toHaveURL(/\?tab=preview$/);

	// Columns that could not be read are said, and the latest version's are not shown for them.
	await pick('v1');
	await expect(
		section.getByText(/columns of v1 could not be read.*the catalog is unavailable/),
	).toBeVisible();
	await expect(section.getByRole('button', { name: 'Columns: all', exact: true })).toBeDisabled();

	await seed(page, {
		[`GET /management/v1/table/${TABLE}/history`]: { status: 403, body: { detail: 'refused' } },
	});
	await page.reload();
	await expect(section.getByText(/versions could not be listed.*not visible to you/)).toBeVisible();
	await pick('v2 · vetted');
	await expect(section.getByRole('button', { name: 'Columns: all 3' })).toBeVisible();
});
