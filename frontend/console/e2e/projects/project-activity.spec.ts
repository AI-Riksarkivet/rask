import { test, expect } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { seed } from '../mock-client';
import { MOCK_CATALOG } from '../ports';

// The governance changes on a project's Activity page. The catalog answers the estate's newest 512 changes, so the page
// cannot say that a project has none.

test('a project’s Activity shows the changes on it, on its roles and on what lies in it, and how many of the estate’s it searched', async ({
	context,
	page,
}, testInfo) => {
	const token = `${TOKEN.admin}:${testInfo.testId}`;
	const add = (event: {
		action: string;
		object_type: string;
		object_id: string;
		object_name?: string;
		extra?: Record<string, unknown>;
	}) =>
		page.request.post(`${MOCK_CATALOG}/__mock/add`, {
			data: { bearer: token, actor: 'user:alice', ...event },
		});
	const deactivated = (warehouse: string) => ({
		action: 'warehouse_deactivated',
		object_type: 'warehouse',
		object_id: `warehouse:${warehouse}`,
	});
	// The catalog names a table by its uuid, and gives the name it had.
	const created = (uuid: string, name: string) => ({
		action: 'table_created',
		object_type: 'table',
		object_id: `table:${uuid}`,
		object_name: name,
	});
	// It names a role by its uuid too, and gives the project the role is in.
	const assigned = (uuid: string, project: string) => ({
		action: 'grant_added',
		object_type: 'grant',
		object_id: `role:${uuid}`,
		extra: { subject: 'user:bob', relation: 'assignee', project },
	});
	await signIn(context, { token });
	await seed(page, token, {
		'GET /management/v1/me': ME_ADMIN,
		'GET /management/v1/projects/acme': {
			project: 'acme',
			warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
			admins: ['user:alice'],
		},
	});
	await add(deactivated('other-wh'));
	await add(created('5e883388-5ab8-46ff-b835-7d29bf4a72f6', 'other-wh$gold$catalog'));
	await add(assigned('9f0e1d2c-3b4a-4958-8675-645342312010', 'other'));
	await page.goto('/projects/acme/activity');
	await expect(
		page.getByText(
			'None of the estate’s newest 512 changes is on this project or anything in it. Older ones are not read here.',
		),
	).toBeVisible();

	await add(deactivated('acme-wh'));
	await add(created('0b1f9c2e-7a31-4c5e-9d42-6f1a2b3c4d5e', 'acme-wh$gold$catalog'));
	await add(assigned('1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d', 'acme'));
	await page.reload();
	const changes = page.getByRole('main').getByRole('listitem');
	await expect(changes.filter({ hasText: 'acme-wh$gold$catalog' })).toContainText('table created');
	await expect(changes.filter({ hasText: 'warehouse:acme-wh' })).toBeVisible();
	await expect(changes.filter({ hasText: 'assignee' })).toHaveCount(1);
	await expect(page.getByText('other-wh')).toHaveCount(0);
	await expect(page.getByText('from the estate’s newest 512. Older ones are not')).toBeVisible();
});
