import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { postsTo, seed as seedFor } from '../mock-client';
import { openSettings } from '../page-settings';

// The maintenance policies in a project's Settings: the project's own, which can be edited here, and those of its
// namespaces and tables.

const DETAIL = {
	project: 'acme',
	warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
	admins: ['user:alice'],
};

/** The project's own policy, and one each for a namespace and a table, which take its place there. */
const POLICIES = {
	project: 'acme',
	buckets: ['acme-bucket'],
	warehouses: ['acme-wh'],
	policies: [
		{
			kind: 'namespace',
			id: 'acme-wh$gold',
			set: true,
			retention_days: 30,
			compact_enabled: true,
			cleanup_enabled: true,
			optimize_indices_enabled: true,
		},
		{
			kind: 'project',
			id: 'acme',
			set: true,
			buckets: ['acme-bucket'],
			retention_days: 90,
			compact_enabled: true,
			cleanup_enabled: true,
			optimize_indices_enabled: true,
		},
		{
			kind: 'table',
			id: 'acme-wh$gold$pages',
			set: true,
			retain_versions: 5,
			compact_enabled: false,
			cleanup_enabled: false,
			optimize_indices_enabled: false,
		},
	],
};

let token: string;

const seed = (page: Page, routes: Record<string, unknown>): Promise<void> =>
	seedFor(page, token, routes);

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await seed(page, {
		'GET /management/v1/me': ME_ADMIN,
		'GET /management/v1/projects/acme': DETAIL,
	});
});

test('a project shows its own policy, that it covers later warehouses too, and the policies that replace it', async ({
	page,
}) => {
	await seed(page, { 'GET /management/v1/projects/acme/policies': POLICIES });
	await page.goto('/projects/acme');
	await expect(page.getByTestId('project-maintenance-fact')).toContainText(
		'Has its own policy, except 2 tables and namespaces with a policy of their own.',
	);
	await openSettings(page, 'Maintenance');

	// The project's own policy, which is not combined with the others: exactly one policy applies to a table.
	await expect(page.getByRole('heading', { name: 'Maintenance' })).toBeVisible();
	await expect(page.getByText('Keep 90 days', { exact: true })).toBeVisible();
	await expect(page.getByRole('button', { name: 'Edit' })).toBeVisible();
	await expect(
		page.getByText('covers every table in all its warehouses, those added later included'),
	).toBeVisible();

	const table = page.getByRole('row').filter({ hasText: 'acme-wh › gold › pages' });
	await expect(table.getByRole('cell').first()).toHaveText('Table');
	await expect(table).toContainText('Maintenance off');
	await expect(table).toContainText('Keep the newest 5');
	for (const href of [
		'/projects/acme/namespaces/acme-wh%24gold',
		'/projects/acme/tables/acme-wh%24gold%24pages',
	]) {
		const link = page.locator(`a[href="${href}"]`);
		await expect(link).toBeVisible();
	}
});

test('a reader who may not see the policies is told so, never that there are none', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/projects/acme/policies': { status: 403, body: { detail: 'forbidden' } },
	});
	await page.goto('/projects/acme');
	await expect(page.getByTestId('project-maintenance-fact')).toHaveText(
		'Shown to the admins of this project',
	);
	await openSettings(page, 'Maintenance');
	await expect(
		page.getByText('Only an admin of this project may see its maintenance policies.'),
	).toBeVisible();
	// Without the button, nobody overwrites a policy that they could not read.
	await expect(page.getByRole('button', { name: 'Set policy' })).toHaveCount(0);
});

test('saving a policy sends the fields the person changed, erases the one they emptied, and leaves the empty ones as they were', async ({
	page,
}) => {
	const own = { ...POLICIES.policies[1], retain_versions: 10 };
	await seed(page, {
		'GET /management/v1/projects/acme/policies': { ...POLICIES, policies: [own] },
		'POST /management/v1/project/acme/policy/set': { ...own, retention_days: 45 },
	});
	await page.goto('/projects/acme');
	await openSettings(page, 'Maintenance');
	await page.getByRole('button', { name: 'Edit' }).click();
	const versions = page.getByLabel('Keep at least this many versions');
	await expect(versions).toHaveAccessibleDescription(
		/Set without days: only this many of the newest are kept/,
	);
	await page.getByLabel('Keep old versions for (days)').fill('45');
	await versions.fill('');
	await page.getByRole('button', { name: 'Save policy' }).click();

	await expect
		.poll(async () => (await postsTo(page, token, '/management/v1/project/acme/policy/set')).length)
		.toBe(1);
	const [body] = (await postsTo(page, token, '/management/v1/project/acme/policy/set')) as [
		Record<string, unknown>,
	];
	expect(body.retention_days).toBe(45);
	// One switch sets all three steps. Cleanup deletes old versions, so it must not stay on when the switch is off.
	expect(body.compact_enabled).toBe(true);
	expect(body.cleanup_enabled).toBe(true);
	expect(body.optimize_indices_enabled).toBe(true);
	// The catalog erases a value sent as `null`, and keeps the value of a field that is left out.
	expect(body.retain_versions).toBeNull();
	for (const absent of ['compact_interval_hours', 'target_rows_per_fragment'])
		expect(body).not.toHaveProperty(absent);
});
