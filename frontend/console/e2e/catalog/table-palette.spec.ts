import { test, expect, type Route } from '@playwright/test';
import { warehouse } from '../warehouse';

// "Jump to a table" (`#lib/search/TablePalette.svelte`). The tests answer every catalog read themselves, because with
// sign-in off the mock catalog's state is shared.

const json = (route: Route, body: unknown, status = 200) =>
	route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

const ME = {
	sub: 'alice',
	name: 'Alice',
	email: 'alice@example.com',
	estate_admin: false,
	can_create_project: false,
	projects: [{ project: 'acme', role: 'member' }],
};
const WAREHOUSE = warehouse('acme-gold');
const FOUND = [
	{ name: 'acme-gold$sales$catalog', uuid: '6f1c8a52-1d0e-4a4b-9a55-0b5d0c3f9e01' },
	{ name: 'acme-gold$sales$catalog_v2', uuid: '6f1c8a52-1d0e-4a4b-9a55-0b5d0c3f9e02' },
].map((table) => ({ ...table, protected: false }));

test('⌘K or Ctrl+K opens the palette, the catalog finds the tables by name, says when there are more, and Enter goes to one', async ({
	page,
}) => {
	const searched: string[] = [];
	await page.route('**/api/catalog/**', (route) => {
		const url = new URL(route.request().url());
		const path = url.pathname.replace(/^.*\/api\/catalog/, '');
		if (path === '/management/v1/me') return json(route, ME);
		if (path === '/management/v1/tables') {
			const q = url.searchParams.get('q') ?? '';
			searched.push(q);
			if (q === 'many')
				return json(route, {
					tables: Array.from({ length: 21 }, (_, i) => ({
						name: `acme-gold$sales$many_${i}`,
						uuid: `many-${i}`,
						protected: false,
					})),
					page_token: null,
				});
			return json(route, { tables: FOUND.filter((t) => t.name.includes(q)), page_token: null });
		}
		if (path === '/management/v1/warehouses/acme-gold') return json(route, WAREHOUSE);
		if (path === '/management/v1/projects/acme')
			return json(route, { project: 'acme', warehouses: [WAREHOUSE], admins: [] });
		return route.fallback();
	});
	await page.goto('/projects/acme');
	await expect(page.getByRole('button', { name: 'Account' })).toBeVisible();

	await page.keyboard.press('ControlOrMeta+k');
	const palette = page.getByRole('dialog', { name: 'Jump to a table' });
	await expect(palette).toBeVisible();
	await expect(palette).toContainText('Type part of a table’s name.');
	expect(searched).toEqual([]);

	await palette.getByLabel('Jump to a table').fill('catalog');
	await expect(palette.getByRole('option')).toHaveText([
		'catalog acme-gold › sales',
		'catalog_v2 acme-gold › sales',
	]);
	await expect(palette.getByRole('option').last().locator('mark')).toHaveText('catalog');
	// One search, sent when the typing has stopped.
	expect(searched).toEqual(['catalog']);
	await expect(palette.getByRole('option').first()).toHaveAttribute(
		'href',
		'/projects/acme/tables/acme-gold%24sales%24catalog',
	);

	// A new word removes the old results at once, so Enter cannot open one of them.
	await palette.getByLabel('Jump to a table').fill('catalog_v');
	await expect(palette.getByRole('option')).toHaveCount(0);
	await page.keyboard.press('Enter');
	await expect(page).toHaveURL(/\/projects\/acme$/);
	await expect(palette.getByRole('option')).toHaveText(['catalog_v2 acme-gold › sales']);
	expect(searched).toEqual(['catalog', 'catalog_v']);

	await palette.getByLabel('Jump to a table').fill('many');
	await expect(palette.getByRole('option')).toHaveCount(20);
	await expect(palette).toContainText('The first 20 matches. Type more of the name.');

	await palette.getByLabel('Jump to a table').fill('catalog');
	await expect(palette.getByRole('option')).toHaveCount(2);
	await expect(palette).not.toContainText('The first');
	await page.keyboard.press('Enter');
	await expect(page).toHaveURL(/\/projects\/acme\/tables\/acme-gold%24sales%24catalog$/);
	await expect(palette).toHaveCount(0);
});

test('the top bar’s button opens it, a search with no match says so, and one refused says why', async ({
	page,
}) => {
	let refuse = false;
	await page.route('**/api/catalog/**', (route) => {
		const url = new URL(route.request().url());
		const path = url.pathname.replace(/^.*\/api\/catalog/, '');
		if (path === '/management/v1/me') return json(route, ME);
		if (path === '/management/v1/tables')
			return refuse
				? json(route, { detail: 'forbidden' }, 403)
				: json(route, { tables: [], page_token: null });
		return route.fallback();
	});
	await page.goto('/projects/acme');
	const button = page.getByRole('button', { name: 'Jump to a table' });
	await expect(button).toHaveAttribute('aria-keyshortcuts', /^(Meta|Control)\+K$/);
	await button.click();
	const palette = page.getByRole('dialog', { name: 'Jump to a table' });
	await palette.getByLabel('Jump to a table').fill('nothing');
	await expect(palette).toContainText('No table you can see matches.');

	refuse = true;
	await palette.getByLabel('Jump to a table').fill('hidden');
	await expect(palette).toContainText('The tables could not be searched: not visible to you.');

	await page.keyboard.press('Escape');
	await expect(palette).toHaveCount(0);
	await expect(button).toBeFocused();
});
