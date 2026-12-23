import { expect, test } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { seed } from '../mock-client';

// The namespace of the table `acme$bronze$pages` is `acme$bronze`. The explorer must offer that one: a question about
// `acme` would be answered for another object.
const NESTED = 'acme$bronze$pages';
/** The last by name, after more tables than one read answers. */
const LAST = 'zulu$raw$scans';
const MANY = Array.from({ length: 120 }, (_, i) => `acme$bulk$t${String(i).padStart(3, '0')}`);

test('the object field offers a table’s own namespace, and finds a table past the first as it is typed', async ({
	context,
	page,
}, testInfo) => {
	const token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await seed(page, token, {
		'GET /management/v1/me': ME_ADMIN,
		'GET /management/v1/tables': { tables: [NESTED, ...MANY, LAST] },
	});
	await page.goto('/settings/access?tab=explorer');
	await page.getByRole('combobox', { name: 'Object', exact: true }).click();
	const offered = page.getByRole('option');
	await expect(offered.filter({ hasText: 'pages' })).toBeVisible();
	await expect(offered.filter({ hasText: 'scans' })).toHaveCount(0);
	const search = page.getByLabel('Object: search');
	await search.fill('scans');
	await expect(offered).toHaveText(['zulu › raw › scans', 'Use scans']);
	await search.fill('bronze');
	await expect(offered).toHaveText(['acme › bronze › pages', 'acme › bronze', 'Use bronze']);
});
