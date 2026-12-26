import { expect, test } from '@playwright/test';
import { ME_ADMIN, ME_MEMBER, signIn, TOKEN } from '../session';
import { seed } from '../mock-client';
import { MOCK_CATALOG } from '../ports';

test.use({ timezoneId: 'UTC' });

test('a project’s Activity is one list of its writes and its governance changes, whose newest five lines the Overview shows, and a reader who is no estate admin gets the writes', async ({
	context,
	page,
}, testInfo) => {
	const token = `${TOKEN.admin}:${testInfo.testId}`;
	const add = (hour: string, event: Record<string, unknown>) =>
		page.request.post(`${MOCK_CATALOG}/__mock/add`, {
			data: { bearer: token, occurred_at: `2023-05-10T${hour}:00Z`, ...event },
		});
	// The catalog names a table and a role by uuid, and gives the name the table had and the project the role is in.
	const created = (uuid: string, name: string) => ({
		action: 'table_created',
		object_type: 'table',
		object_id: `table:${uuid}`,
		object_name: name,
	});
	const assigned = (uuid: string, project: string) => ({
		action: 'grant_added',
		object_type: 'grant',
		object_id: `role:${uuid}`,
		extra: { subject: 'user:bob', relation: 'assignee', project },
	});
	const commit = (at: string, version: number, operation: string, table = 'pages') => ({
		table: `acme-wh$raw$${table}`,
		uuid: `uuid-of-${table}`,
		version,
		operation,
		author: 'user:dora',
		committed_at: at,
	});
	const commits = '/management/v1/projects/acme/commits?limit=200';
	await page.clock.setFixedTime(new Date('2023-05-10T15:30:00Z'));
	await signIn(context, { token });
	await seed(page, token, {
		'GET /management/v1/me': ME_ADMIN,
		'GET /management/v1/projects/acme': {
			project: 'acme',
			warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
			admins: ['user:alice'],
		},
		[`GET ${commits}`]: {
			project: 'acme',
			complete: true,
			page_token: 'older',
			commits: [
				commit('2023-05-10T14:00:00Z', 2, 'insert'),
				// The commit of the create that the events tell of too.
				commit('2023-05-10T12:00:01Z', 1, 'create_table'),
				commit('2023-05-08T09:00:00Z', 7, 'insert', 'old'),
			],
		},
		[`GET ${commits}&page_token=older`]: {
			project: 'acme',
			complete: true,
			page_token: null,
			commits: [
				commit('2023-05-07T09:00:00Z', 1, 'create_table', 'second'),
				commit('2023-05-07T08:59:00Z', 1, 'create_table', 'first'),
			],
		},
	});
	await add('08:00', { ...assigned('9f0e1d2c-3b4a-4958-8675-645342312010', 'other') });
	await add('09:00', { ...assigned('1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d', 'acme') });
	await add('11:00', created('5e883388-5ab8-46ff-b835-7d29bf4a72f6', 'other-wh$gold$catalog'));
	await add('12:00', created('uuid-of-pages', 'acme-wh$raw$pages'));

	await page.goto('/projects/acme/activity');
	const main = page.getByRole('main');
	const lines = main.locator('[data-slot="change-line"]');
	await expect(lines).toContainText([
		'dora added rows to acme-wh › raw › pages',
		'alice created the table acme-wh › raw › pages',
		'alice added bob to the role',
		'dora added rows to acme-wh › raw › old',
	]);
	await expect(lines).toHaveCount(4);
	await expect(main.locator('[data-slot="list-border"]')).toHaveText([
		'Older governance changes are not read here. Further back, this list has only writes.',
	]);
	const unread = main.getByText('Some writes are not read yet.');
	await expect(unread).toBeVisible();
	await main.getByRole('button', { name: 'Show older writes' }).click();
	await expect(lines.nth(4)).toContainText('dora created 2 tables in acme-wh › raw');
	await expect(main.getByRole('button', { name: 'Show older writes' })).toHaveCount(0);
	await expect(unread).toHaveCount(0);
	await main.getByRole('radio', { name: 'Writes 4' }).click();
	await expect(lines).toHaveCount(3);

	await seed(page, token, {
		[`GET ${commits}`]: {
			project: 'acme',
			complete: false,
			page_token: null,
			commits: Array.from({ length: 9 }, (_, i) =>
				commit(`2023-05-10T14:0${9 - i}:00Z`, 1, 'insert', `t${i}`),
			),
		},
	});
	await page.goto('/projects/acme');
	const latest = main.getByRole('list', { name: 'Latest changes' });
	await expect(latest.locator('[data-slot="change-line"]')).toHaveCount(5);
	await expect(latest).toContainText('10 May, 14:09');

	await seed(page, token, { 'GET /management/v1/me': ME_MEMBER });
	await page.goto('/projects/acme/activity');
	await expect(main.getByText('Only an estate admin sees the governance changes')).toBeVisible();
	await expect(main.getByText('Writes to tables that you may not see are left out')).toBeVisible();
	await expect(lines).toHaveCount(9);
	await expect(main.getByRole('radio')).toHaveCount(0);
});
