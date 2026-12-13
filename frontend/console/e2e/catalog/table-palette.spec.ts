import { test, expect, type Route } from '@playwright/test';

// Jump to a table (`#lib/search/TablePalette.svelte`): the top bar's palette, opened with ⌘K / Ctrl+K
// or its button, searches the catalog's table search door (`GET /management/v1/tables?q=`) and goes to
// the table picked. Every catalog read these pages make is answered here, so nothing is seeded into the
// auth-off origin's shared mock.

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
const WAREHOUSE = {
	id: 'acme-gold',
	project: 'acme',
	bucket: 'acme-gold',
	root_uri: 's3://acme-gold',
	status: 'active',
	created_at: '2026-07-01T00:00:00Z',
};
const FOUND = [
	{ name: 'acme-gold$sales$catalog', uuid: '6f1c8a52-1d0e-4a4b-9a55-0b5d0c3f9e01' },
	{ name: 'acme-gold$sales$catalog_v2', uuid: '6f1c8a52-1d0e-4a4b-9a55-0b5d0c3f9e02' },
];

test('⌘K or Ctrl+K opens the palette, the catalog finds the tables by name, and Enter goes to one', async ({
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
	// Nothing is asked before anything is typed.
	await expect(palette).toContainText('Type part of a table’s name.');
	expect(searched).toEqual([]);

	await palette.getByLabel('Jump to a table').fill('catalog');
	await expect(palette.getByRole('option')).toHaveText([
		'acme-gold › sales › catalog',
		'acme-gold › sales › catalog_v2',
	]);
	// One search for the word typed, sent once typing settled.
	expect(searched).toEqual(['catalog']);
	await expect(palette.getByRole('option').first()).toHaveAttribute(
		'href',
		'/projects/acme/tables/acme-gold%24sales%24catalog',
	);

	// A new word drops the last word's rows at once: Enter before its answer goes nowhere.
	await palette.getByLabel('Jump to a table').fill('catalog_v');
	await expect(palette.getByRole('option')).toHaveCount(0);
	await page.keyboard.press('Enter');
	await expect(page).toHaveURL(/\/projects\/acme$/);
	await expect(palette.getByRole('option')).toHaveText(['acme-gold › sales › catalog_v2']);
	expect(searched).toEqual(['catalog', 'catalog_v']);

	await palette.getByLabel('Jump to a table').fill('catalog');
	await expect(palette.getByRole('option')).toHaveCount(2);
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
