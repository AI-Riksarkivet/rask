import { test, expect, type Page } from '@playwright/test';
import { MOCK_CATALOG } from './ports';
import type { MockCall } from '../mock-client';
import { openSettings } from '../page-settings';
import { cellUnder } from '../table-cell';
import { warehouse } from '../warehouse';
import { ME_MEMBER, mockMe, signIn, TOKEN } from './session';

// A project's list of warehouses, the dialog that creates one, and a warehouse's page with its settings.

const WH = warehouse('acme-wh', { bucket: 'acme-bucket' });
const GOLD = warehouse('acme-gold', {
	bucket: 'acme-gold-bucket',
	status: 'deactivated',
	effective_delete_profile: { mode: 'hard', grace_days: null },
});
const RECORD = 'GET /management/v1/warehouses/acme-wh';

test.use({ timezoneId: 'UTC' });

let token: string;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

/** The writes sent to a path that starts so, oldest first. */
const postsTo = async (page: Page, path: string): Promise<MockCall[]> => {
	const res = await page.request.get(`${MOCK_CATALOG}/__mock/calls`, {
		headers: { authorization: `Bearer ${token}` },
	});
	return ((await res.json()) as { calls: MockCall[] }).calls.filter(
		(c) => c.method === 'POST' && c.path.startsWith(path),
	);
};

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await seed(page, {
		'GET /management/v1/warehouses': { warehouses: [WH, GOLD] },
		[RECORD]: WH,
		'GET /management/v1/warehouses/acme-wh/statistics': {
			tables: 13,
			namespaces: 12,
			children: [],
		},
	});
});

test('the list says what each warehouse holds, what becomes of a drop in it, and which one is stopped', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/warehouses/acme-gold/statistics': { status: 503, body: { detail: 'down' } },
	});
	await page.goto('/projects/acme/warehouses');
	const link = (id: string) => page.getByRole('cell').getByRole('link', { name: id, exact: true });
	const cells = async (id: string) =>
		await Promise.all(
			['Holds', 'Bucket', 'Dropped things', 'Status'].map(
				async (header) => await cellUnder(page, link(id), header),
			),
		);
	for (const [id, says] of [
		['acme-wh', ['13 tables in 12 namespaces', 'acme-bucket', 'Kept for 7 days', 'Active']],
		['acme-gold', ['Not read', 'acme-gold-bucket', 'Deleted at once', 'Deactivated']],
	] as const)
		for (const [i, cell] of (await cells(id)).entries())
			await expect(cell).toHaveText(says[i] ?? '');
	await expect(page.getByTestId('list-count')).toHaveText('2 warehouses');
});

test('New warehouse says that a name is taken before anything is sent, and keeps a refusal beside what was typed', async ({
	page,
}) => {
	const door = 'POST /management/v1/warehouses';
	await seed(page, {
		[door]: { status: 409, body: { code: 2, detail: "bucket 'old' belongs to another warehouse" } },
	});
	await page.goto('/projects/acme/warehouses');
	await page.getByRole('button', { name: 'New warehouse' }).click();
	const dialog = page.getByRole('dialog', { name: 'New warehouse' });
	const name = dialog.getByLabel('Name', { exact: true });
	const create = dialog.getByRole('button', { name: 'Create warehouse' });
	await expect(create).toBeDisabled();
	await expect(name).not.toHaveAttribute('aria-invalid', 'true');
	await name.fill('acme-wh');
	await expect(dialog).toContainText('There is a warehouse acme-wh already.');
	await expect(create).toBeDisabled();

	await name.fill('acme-new');
	await dialog.getByLabel('Bucket', { exact: true }).fill('old');
	await dialog.getByRole('checkbox', { name: /^Adopt a bucket that exists/ }).click();
	await dialog.getByLabel('What is dropped in it').click();
	await page.getByRole('option', { name: 'Is kept for some days' }).click();
	await dialog.getByRole('textbox', { name: 'Days' }).fill('30');
	await create.click();
	await expect(dialog.getByRole('alert')).toHaveText(
		"The catalog refused it: bucket 'old' belongs to another warehouse.",
	);
	await expect(name).toHaveValue('acme-new');

	const made = warehouse('acme-new', { bucket: 'old' });
	await seed(page, {
		[door]: made,
		'GET /management/v1/warehouses': { warehouses: [WH, GOLD, made] },
	});
	await create.click();
	await expect(page.getByText('Created the warehouse acme-new', { exact: true })).toBeVisible();
	await expect(dialog).toHaveCount(0);
	await expect(page.getByRole('row', { name: /acme-new/ })).toBeVisible();
	expect((await postsTo(page, '/management/v1/warehouses')).at(-1)?.body).toEqual({
		id: 'acme-new',
		project: 'acme',
		bucket: 'old',
		adopt_bucket: true,
		delete_profile: { mode: 'soft', grace_days: 30 },
	});
});

test('a warehouse’s page has its facts, how to connect to it and who can reach it under a tab each', async ({
	page,
}) => {
	await page.goto('/projects/acme/warehouses/acme-wh');
	const main = page.locator('#main-content');
	await expect(page.getByRole('tab')).toHaveText([/overview/i, /connect/i, /access/i]);
	await expect(main).toContainText('s3://acme-bucket');
	await expect(main).toContainText('Can be restored for 7 days');
	await expect(main.getByText('1 Jul 2023, 00:00', { exact: true })).toBeVisible();
	await expect(page.getByTestId('access-grants')).toHaveCount(0);

	await page.getByRole('tab', { name: 'connect' }).click();
	await expect(page).toHaveURL(/[?&]tab=connect$/);
	await expect(main).toContainText('ListNamespacesRequest(id=["acme-wh"])');
	await page.getByRole('tab', { name: 'access' }).click();
	await expect(page.getByTestId('access-grants')).toBeVisible();
});

test('stopping a warehouse asks first and says what stops, and starting it asks nothing', async ({
	page,
}) => {
	const stopped = { ...WH, status: 'deactivated' };
	/** The writes sent about the warehouse. */
	const writes = async (): Promise<string[]> =>
		(await postsTo(page, '/management/v1/warehouses/acme-wh/')).map(
			(c) => c.path.split('/').at(-1) ?? '',
		);
	await seed(page, {
		'POST /management/v1/warehouses/acme-wh/deactivate': stopped,
		'POST /management/v1/warehouses/acme-wh/activate': WH,
	});
	await page.goto('/projects/acme/warehouses/acme-wh');
	const panel = await openSettings(page, 'Stop or start');
	await panel.getByRole('button', { name: 'Deactivate' }).click();
	const question = page.getByRole('alertdialog', { name: 'Deactivate warehouse acme-wh?' });
	await expect(question).toContainText(
		'the catalog refuses every read and write of what is in it (13 tables in 12 namespaces). A storage credential it has given out works until it expires.',
	);
	expect(await writes()).toEqual([]);

	// Read after the write.
	await seed(page, { [RECORD]: stopped });
	await question.getByRole('button', { name: 'Deactivate' }).click();
	await expect(panel).toContainText('The warehouse is deactivated');
	await panel.getByRole('button', { name: 'Activate', exact: true }).click();
	await expect.poll(writes).toEqual(['deactivate', 'activate']);
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
});

test('a protected warehouse cannot be deleted until its name is typed to clear the protection', async ({
	page,
}) => {
	const door = 'POST /management/v1/warehouses/acme-wh/protection';
	await seed(page, { [door]: { id: 'acme-wh', protected: true, set_by: 'user:alice' } });
	await page.goto('/projects/acme/warehouses/acme-wh');
	const panel = await openSettings(page, 'Protect or delete');
	const guard = panel.getByRole('switch', { name: 'Protected' });
	const remove = panel.getByRole('button', { name: 'Delete warehouse' });
	await expect(guard).not.toBeChecked();
	await expect(remove).toBeEnabled();
	await guard.click();
	await expect(guard).toBeChecked();
	await expect(remove).toBeDisabled();

	await seed(page, { [door]: { id: 'acme-wh', protected: false, set_by: null } });
	await guard.click();
	const question = page.getByRole('alertdialog', { name: 'Clear the protection of acme-wh' });
	const clear = question.getByRole('button', { name: 'Clear protection' });
	await expect(clear).toBeDisabled();
	await question.getByLabel('Type acme-wh to confirm').fill('acme-wh');
	await clear.click();
	await expect(guard).not.toBeChecked();
	await expect(remove).toBeEnabled();
	const sent = await postsTo(page, '/management/v1/warehouses/acme-wh/protection');
	expect(sent.map((c) => c.body)).toEqual([{ protected: true }, { protected: false }]);
});

test('the skip link reaches the content', async ({ page }) => {
	await page.goto('/projects/acme/warehouses');
	await expect(page.getByRole('link', { name: 'acme-gold' })).toBeVisible();
	// The first Tab reaches the link that skips the sidebar.
	await page.keyboard.press('Tab');
	await expect(page.getByRole('link', { name: 'Skip to content' })).toBeFocused();
	await page.keyboard.press('Enter');
	await expect(page.locator('#main-content')).toBeFocused();
});

test('a person who is not an estate admin never reads the estate-only events feed', async ({
	context,
	page,
}, testInfo) => {
	token = `${TOKEN.member}:${testInfo.testId}`;
	await context.clearCookies();
	await signIn(context, { token });
	await mockMe(page, ME_MEMBER);
	await seed(page, { 'GET /management/v1/warehouses': { warehouses: [WH, GOLD] } });
	const polled: string[] = [];
	page.on('request', (req) => {
		const path = new URL(req.url()).pathname;
		if (path.endsWith('/management/v1/events')) polled.push(path);
	});
	await page.clock.install();
	await page.goto('/projects/acme/warehouses');
	await expect(page.getByRole('link', { name: 'acme-gold' })).toBeVisible();
	// Longer than one poll interval of the events.
	await page.clock.runFor(6_000);
	// The page that refuses the reader does not poll either.
	await page.goto('/admin');
	await expect(
		page.getByRole('heading', { name: 'You don’t have access to Events', level: 1 }),
	).toBeVisible();
	expect(polled).toEqual([]);
});
