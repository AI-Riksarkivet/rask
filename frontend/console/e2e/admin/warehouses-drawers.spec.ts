import { test, expect, type Page } from '@playwright/test';
import { ME_MEMBER, mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';

// A project's list of warehouses. A click on a row opens a drawer with the record; a click on a link or button in the row
// does not.

const WAREHOUSES = [
	{
		id: 'acme-wh',
		project: 'acme',
		bucket: 'acme-bucket',
		root_uri: 's3://acme-bucket',
		status: 'active',
		created_at: '2026-07-01T00:00:00Z',
	},
	{
		id: 'acme-gold',
		project: 'acme',
		bucket: 'acme-gold-bucket',
		root_uri: 's3://acme-gold-bucket',
		created_at: '2026-07-01T00:00:00Z',
		status: 'active',
	},
];

test.use({ timezoneId: 'UTC' });

let token: string;

const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await mockMe(page);
	await seed(page, { 'GET /management/v1/warehouses': { warehouses: WAREHOUSES } });
});

test('a warehouse row opens the full record with its project link', async ({ page }) => {
	await page.goto('/projects/acme/warehouses');
	// The cell with the bucket holds no link or button.
	await page.locator('tbody tr').getByText('acme-gold-bucket', { exact: true }).click();
	const drawer = page.getByRole('dialog');
	await expect(drawer).toContainText('acme-gold');
	await expect(drawer).toContainText('s3://acme-gold-bucket');
	const jump = drawer.getByRole('link', { name: 'acme', exact: true });
	await expect(jump).toHaveAttribute('href', '/projects/acme');
	await expect(drawer).toContainText('2026-07-01 00:00:00 UTC');
});

test('deactivating a warehouse asks first and says what stops, and activating one asks nothing', async ({
	page,
}) => {
	const [warehouse, other] = WAREHOUSES;
	const stopped = { ...warehouse, status: 'deactivated' };
	/** The writes sent about the warehouse. */
	const writes = async (): Promise<string[]> => {
		const res = await page.request.get(`${MOCK_CATALOG}/__mock/calls`, {
			headers: { authorization: `Bearer ${token}` },
		});
		const { calls } = (await res.json()) as { calls: { method: string; path: string }[] };
		return calls
			.filter((c) => c.method === 'POST' && c.path.startsWith('/management/v1/warehouses/acme-wh/'))
			.map((c) => c.path.split('/').at(-1) ?? '');
	};
	await seed(page, {
		'GET /management/v1/warehouses/acme-wh/statistics': { tables: 13, namespaces: 12 },
		'POST /management/v1/warehouses/acme-wh/deactivate': stopped,
		'POST /management/v1/warehouses/acme-wh/activate': warehouse,
	});
	await page.goto('/projects/acme/warehouses');
	const row = page.locator('tbody tr').filter({ hasText: 'acme-bucket' });
	await row.getByRole('button', { name: 'deactivate' }).click();
	const question = page.getByRole('alertdialog', { name: 'Deactivate warehouse acme-wh?' });
	await expect(question).toContainText(
		'the catalog refuses every read and write of what is in it: 13 tables in 12 namespaces. A storage credential it has given out works until it expires.',
	);
	expect(await writes()).toEqual([]);

	// Read after the write.
	await seed(page, { 'GET /management/v1/warehouses': { warehouses: [stopped, other] } });
	await question.getByRole('button', { name: 'Deactivate' }).click();
	await expect(row).toContainText('deactivated');
	await row.getByRole('button', { name: 'activate', exact: true }).click();
	await expect.poll(writes).toEqual(['deactivate', 'activate']);
	await expect(page.getByRole('alertdialog')).toHaveCount(0);
});

test('Enter on a row action opens only that action, and the skip link reaches the content', async ({
	page,
}) => {
	await page.goto('/projects/acme/warehouses');
	await expect(page.getByRole('link', { name: 'acme-gold' })).toBeVisible();
	// The first Tab reaches the link that skips the sidebar.
	await page.keyboard.press('Tab');
	const skip = page.getByRole('link', { name: 'Skip to content' });
	await expect(skip).toBeFocused();
	await page.keyboard.press('Enter');
	await expect(page.locator('#main-content')).toBeFocused();

	await page.getByRole('button', { name: 'Delete warehouse acme-wh', exact: true }).focus();
	await page.keyboard.press('Enter');
	// Only the delete dialog opens; the row's drawer stays shut.
	const dialogs = page.getByRole('dialog');
	await expect(dialogs).toHaveCount(1);
	await expect(dialogs).toContainText('acme-wh');
	await expect(page.getByText('This warehouse’s entry in the catalog.')).toHaveCount(0);
});

test('a person who is not an estate admin never reads the estate-only events feed', async ({
	context,
	page,
}, testInfo) => {
	token = `${TOKEN.member}:${testInfo.testId}`;
	await context.clearCookies();
	await signIn(context, { token });
	await mockMe(page, ME_MEMBER);
	await seed(page, { 'GET /management/v1/warehouses': { warehouses: WAREHOUSES } });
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
