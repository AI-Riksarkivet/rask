import { expect, test } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { seed as seedFor } from '../mock-client';

// The namespace of the table `acme$bronze$pages` is `acme$bronze`. The Users & roles page must offer that one: a check of
// `acme` would answer for another object.
const NESTED = 'acme$bronze$pages';
const FLAT = 'db1$t';
/** They stand between the two by name and fill the first hundred, so `FLAT` is found by typing alone. */
const MANY = Array.from({ length: 120 }, (_, i) => `acme$bulk$t${String(i).padStart(3, '0')}`);

let token: string;

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await seedFor(page, token, {
		'GET /management/v1/me': ME_ADMIN,
		'GET /management/v1/tables': { tables: [NESTED, FLAT, ...MANY] },
	});
});

test('the object field offers the first tables and their parent namespaces, and finds the others as a name is typed', async ({
	page,
}) => {
	await page.goto('/settings/access');
	// The sign-in redirects first, and a read of the options that a redirect interrupts would fail the test.
	await expect(page.getByText(/^Only the first 100 tables are offered/)).toBeVisible();

	const options = page.locator('#access-objects option');
	const values = () => options.evaluateAll((els) => els.map((e) => (e as HTMLOptionElement).value));
	await expect.poll(values).toContain(`table:${NESTED}`);
	const offered = await values();
	expect(offered).toContain('namespace:acme$bronze');
	expect(offered).not.toContain('namespace:acme');
	expect(offered).not.toContain(`table:${FLAT}`);

	await page.getByLabel('Object', { exact: true }).fill('table:db1');
	await expect.poll(values).toEqual([`table:${FLAT}`, 'namespace:db1']);
});
