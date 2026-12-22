import { test, expect } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { seed } from '../mock-client';
import { MOCK_CATALOG } from '../ports';

// The governance changes on a project's Activity page. The catalog answers the estate's newest 512 changes, so the page
// cannot say that a project has none.

test('a person reads how many of the estate’s changes were searched, whether or not one is on this project', async ({
	context,
	page,
}, testInfo) => {
	const token = `${TOKEN.admin}:${testInfo.testId}`;
	const add = (object_id: string) =>
		page.request.post(`${MOCK_CATALOG}/__mock/add`, {
			data: {
				bearer: token,
				action: 'warehouse_deactivated',
				object_type: 'warehouse',
				object_id,
				actor: 'user:alice',
			},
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
	await add('warehouse:other-wh');
	await page.goto('/projects/acme/activity');
	await expect(
		page.getByText(
			'None of the estate’s newest 512 changes is on this project or its warehouses. Older ones are not read here.',
		),
	).toBeVisible();

	await add('warehouse:acme-wh');
	await page.reload();
	await expect(page.getByRole('listitem').filter({ hasText: 'warehouse:acme-wh' })).toBeVisible();
	await expect(page.getByText('warehouse:other-wh')).toHaveCount(0);
	await expect(page.getByText('from the estate’s newest 512. Older ones are not')).toBeVisible();
});
