import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { postsTo, seed as seedFor } from '../mock-client';
import { MOCK_CATALOG } from '../ports';
import { contrastRatios } from '../contrast';
import { accessGraph, expectPerson, giveAccess, peopleOn, takeBack } from '../access-page';

// A project's Overview: its admins, its hierarchy, its labels and its latest commits.

const DETAIL = {
	project: 'acme',
	warehouses: [
		{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' },
		{ id: 'acme-gold', bucket: 'gold-bucket', status: 'deactivated' },
	],
	admins: ['user:alice', 'role:7d2c0f4e-5b1a-4c3e-9f6d-2a8b1c0e9f3a#assignee'],
};

let token: string;

const seed = (page: Page, routes: Record<string, unknown>): Promise<void> =>
	seedFor(page, token, routes);

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await seed(page, { 'GET /management/v1/me': ME_ADMIN });
});

test('the summary lists its effective admins and no warehouse table of its own', async ({
	page,
}) => {
	await seed(page, { 'GET /management/v1/projects/acme': DETAIL });
	await page.goto('/projects/acme');
	await expect(page.getByRole('heading', { name: 'acme', exact: true })).toBeVisible();
	await expect(page.getByRole('heading', { name: 'Admins', exact: true })).toBeVisible();

	// The warehouses have a page of their own.
	await expect(page.getByRole('heading', { name: 'Warehouses', exact: true })).toHaveCount(0);

	// An admin can be a person or everyone who has a role (`role:<id>#assignee`).
	await expect(page.getByText('alice', { exact: true })).toBeVisible();
	await expect(page.getByText('user:alice', { exact: true })).toHaveCount(0);
	await expect(
		page.getByText('role:7d2c0f4e-5b1a-4c3e-9f6d-2a8b1c0e9f3a#assignee', { exact: true }),
	).toBeVisible();
});

test('every rung of the hierarchy graph reads against its own box, in dark and in light', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/projects/acme': DETAIL,
		'GET /v1/namespace/acme-wh/list': { namespaces: ['gold', 'silver'] },
	});
	await page.goto('/projects/acme');
	await expect(page.getByRole('link', { name: /^Namespace gold/ })).toBeVisible();
	await page.addStyleTag({ content: '* { transition: none !important; }' });
	// Switched through the menu: the graph takes its mode from the `appearance` store, which a class set on `<html>` does not
	// change.
	const modes: boolean[] = [];
	for (const step of ['as loaded', 'toggled']) {
		if (step === 'toggled') {
			await page.getByRole('button', { name: 'Account' }).click();
			await page.getByRole('menuitem', { name: 'Toggle theme' }).click();
		}
		const dark = await page.evaluate(() => document.documentElement.classList.contains('dark'));
		modes.push(dark);
		const names = await contrastRatios(
			page,
			'[data-slot="hierarchy-node"] [data-slot="hierarchy-node-name"]',
		);
		expect(names.map((n) => n.text)).toEqual(expect.arrayContaining(['acme-wh', 'gold', 'silver']));
		for (const name of names)
			expect(name.ratio, `${name.text} node, dark=${dark}`).toBeGreaterThanOrEqual(4.5);
	}
	expect(new Set(modes).size).toBe(2);
});

test('the hierarchy graph is drawn whole inside its box at a readable zoom, under the admins', async ({
	page,
}) => {
	const namespaces = ['bronze', 'cleaned', 'gold', 'raw', 'served', 'silver', 'demo', 'notes'];
	await seed(page, {
		'GET /management/v1/projects/acme': DETAIL,
		'GET /v1/namespace/acme-wh/list': { namespaces },
		...Object.fromEntries(
			namespaces.map((ns) => [
				`GET /v1/namespace/acme-wh%24${ns}/table/list`,
				{ tables: [`${ns}_a`, `${ns}_b`] },
			]),
		),
	});
	await page.setViewportSize({ width: 1440, height: 900 });
	await page.goto('/projects/acme');
	await expect(page.locator('[data-slot="hierarchy-node"]', { hasText: 'notes_b' })).toHaveCount(1);
	await expect(page.getByRole('heading', { name: 'Admins', exact: true })).toBeInViewport();
	// Every node and edge lies inside the graph's box.
	await expect
		.poll(
			() =>
				page.evaluate(() => {
					const frame = document.querySelector('[data-slot="project-hierarchy"]');
					if (frame === null) return ['no graph'];
					const outer = frame.getBoundingClientRect();
					const drawn = frame.querySelectorAll(
						'[data-slot="hierarchy-node"], .svelte-flow__edge-path',
					);
					return [...drawn].flatMap((el) => {
						const r = el.getBoundingClientRect();
						const inside =
							r.left >= outer.left - 1 &&
							r.right <= outer.right + 1 &&
							r.top >= outer.top - 1 &&
							r.bottom <= outer.bottom + 1;
						return inside ? [] : [el.textContent || el.getAttribute('d') || el.tagName];
					});
				}),
			{ message: 'drawn outside the box' },
		)
		.toEqual([]);
	// The names must stay readable, so the graph may not be made much smaller to fit.
	const zoom = await page
		.locator('[data-slot="project-hierarchy"] .svelte-flow__viewport')
		.evaluate((el) => new DOMMatrixReadOnly(getComputedStyle(el).transform).a);
	expect(zoom).toBeGreaterThanOrEqual(0.8);
});

test('the hierarchy links to each object’s page, and Tab goes from link to link, down the tree', async ({
	page,
}) => {
	// More than the graph's box has room for, so it is drawn from its top.
	const namespaces = Array.from({ length: 24 }, (_, i) => `ns-${String(i).padStart(2, '0')}`);
	await seed(page, {
		'GET /management/v1/projects/acme': DETAIL,
		'GET /v1/namespace/acme-wh/list': { namespaces },
	});
	await page.goto('/projects/acme');
	const node = (name: string) => page.locator('[data-slot="hierarchy-node"]', { hasText: name });
	await expect(node('acme-wh')).toHaveAttribute('href', '/projects/acme/warehouses/acme-wh');
	await expect(node('ns-00')).toHaveAttribute('href', '/projects/acme/namespaces/acme-wh%24ns-00');
	await expect(node('acme-gold')).toHaveAttribute('href', '/projects/acme/warehouses/acme-gold');
	await expect(node('acme-gold')).not.toBeInViewport();
	await node('acme-wh').focus();
	for (const next of [...namespaces, 'acme-gold']) {
		await page.keyboard.press('Tab');
		await expect(node(next)).toBeFocused();
		await expect(node(next)).toBeInViewport({ ratio: 0.99 });
	}
	const crumbs = page.getByRole('navigation', { name: 'Breadcrumb' }).locator('li');
	await expect(crumbs).toHaveText(['acme']);
});

test('a project the reader cannot see reads as missing or not theirs, never as an empty project', async ({
	page,
}) => {
	// The catalog gives somebody who is not a member the same 404 as for a project that does not exist.
	await page.route('**/api/catalog/management/v1/projects/secret', (route) =>
		route.fulfill({
			status: 404,
			contentType: 'application/problem+json',
			body: JSON.stringify({
				code: 1,
				title: 'ProjectNotFoundError',
				detail: 'project not found: secret',
			}),
		}),
	);
	const sent: string[] = [];
	page.on('request', (req) => sent.push(new URL(req.url()).pathname));
	await page.goto('/projects/secret');
	await expect(
		page.getByText('that you can see: it does not exist, or you hold no grant on it.'),
	).toBeVisible();
	expect(sent.filter((p) => p.endsWith('/projects/secret/policies'))).toEqual([]);
	expect(sent.filter((p) => p.endsWith('/management/v1/events'))).toEqual([]);
	await expect(page.getByTestId('project-not-visible')).toContainText('No project secret that');
	// The page must not look like a project without admins.
	await expect(page.getByRole('heading', { name: 'Admins' })).toHaveCount(0);
	// Its lists answer the same, still under their own names.
	await page.goto('/projects/secret/tables');
	await expect(page.getByTestId('project-not-visible')).toBeVisible();
	await expect(page).toHaveTitle('Tables · secret · rask');
	await expect(page.getByRole('heading', { level: 1 })).toHaveText('Tables');
});

test('a visit to a project reads the project once', async ({ page }) => {
	await seed(page, { 'GET /management/v1/projects/acme': DETAIL });
	const reads: string[] = [];
	page.on('request', (req) => {
		if (new URL(req.url()).pathname.endsWith('/management/v1/projects/acme')) reads.push(req.url());
	});
	// The list and the tree beside it both read the project.
	await page.goto('/projects/acme/tables');
	await expect(page.getByRole('treeitem', { name: 'acme-wh' })).toBeVisible();
	await page.waitForLoadState('networkidle');
	expect(reads).toHaveLength(1);
});

test('a project admin defines a label on the project page, evolves it and renames it', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/projects/acme': DETAIL,
		'POST /management/v1/access/my-permissions': {
			results: [{ kind: 'project', id: 'acme', permissions: { can_administer: true } }],
		},
	});
	await page.goto('/projects/acme');
	const labels = page.getByTestId('project-labels');
	await expect(labels).toContainText('This project defines no label yet.');

	const form = labels.getByRole('form', { name: 'Define a label' });
	await form.getByLabel('Label name').fill('sensitivity');
	await form.getByLabel('Label kind').click();
	await page.getByRole('option', { name: 'one of a list' }).click();
	await expect(form.getByRole('button', { name: 'Define label' })).toBeDisabled();
	await form.getByLabel('Allowed values').fill('internal, restricted');
	await form.getByLabel('Label description').fill('How tightly the data is held');
	await form.getByRole('button', { name: 'Define label' }).click();

	const row = labels.getByRole('row').filter({ hasText: 'sensitivity' });
	await expect(row).toContainText('one of a list');
	await expect(row).toContainText('tables');
	await expect(row).toContainText('internal, restricted');
	await expect(row).toContainText('How tightly the data is held');

	// The kind of a label is fixed. Its scope and its values can only grow.
	await row.getByRole('button', { name: 'Evolve label sensitivity' }).click();
	const evolve = labels.getByRole('form', { name: 'Evolve label sensitivity' });
	await expect(evolve.getByLabel('Label kind')).toBeDisabled();
	await evolve.getByRole('checkbox', { name: 'namespaces' }).click();
	await evolve.getByRole('button', { name: 'Save label' }).click();
	await expect(row).toContainText('namespaces, tables');

	await form.getByLabel('Label name').fill('pii');
	await form.getByRole('button', { name: 'Define label' }).click();
	await expect(labels.getByRole('row').filter({ hasText: 'pii' })).toBeVisible();
	await row.getByRole('button', { name: 'Rename label sensitivity' }).click();
	const rename = page.getByRole('dialog', { name: 'Rename label sensitivity' });
	await expect(rename).toContainText('The tables and namespaces that carry it keep it');
	await rename.getByLabel('New name').fill('pii');
	await rename.getByRole('button', { name: 'Rename label' }).click();
	await expect(rename.getByRole('alert')).toHaveText(
		"The catalog refused it: project 'acme' already defines a label named 'pii'.",
	);
	await rename.getByLabel('New name').fill('secrecy');
	await rename.getByRole('button', { name: 'Rename label' }).click();
	await expect(rename).toHaveCount(0);
	await expect(labels.getByRole('row').filter({ hasText: 'secrecy' })).toContainText(
		'internal, restricted',
	);
	await expect(row).toHaveCount(0);
});

test('deleting a label waits for its name, typed, and one still attached stays, with the catalog’s reason', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/projects/acme': DETAIL,
		'POST /management/v1/access/my-permissions': {
			results: [{ kind: 'project', id: 'acme', permissions: { can_administer: true } }],
		},
	});
	await page.request.post(`${MOCK_CATALOG}/__mock/labels`, {
		data: {
			bearer: token,
			definitions: [{ project: 'acme', name: 'pii', scope: ['table'], kind: 'marker' }],
			objects: [{ kind: 'table', id: 'acme-wh$raw$a', project: 'acme', labels: { pii: null } }],
		},
	});
	await page.goto('/projects/acme');
	const labels = page.getByTestId('project-labels');
	await labels.getByRole('button', { name: 'Delete label pii' }).click();
	const question = page.getByRole('alertdialog', { name: 'Delete label pii' });
	await expect(question.getByRole('button', { name: 'Delete label' })).toBeDisabled();
	await question.getByLabel('Type pii to confirm').fill('pii');
	await question.getByRole('button', { name: 'Delete label' }).click();
	await expect(question.getByRole('alert')).toHaveText(
		"The catalog refused it: label 'pii' is still attached to 1 object.",
	);
	await question.getByRole('button', { name: 'Cancel' }).click();
	await expect(labels.getByRole('row').filter({ hasText: 'pii' })).toBeVisible();

	// Whoever may not define a label is offered no write, and an unanswered question says so.
	const PERMISSIONS = 'POST /management/v1/access/my-permissions';
	const offered = labels.getByRole('button').or(labels.getByRole('form'));
	const note = labels.getByTestId('permissions-unanswered');
	const refused = { kind: 'project', id: 'acme', permissions: { can_administer: false } };
	await seed(page, { [PERMISSIONS]: { results: [refused] } });
	const answered = page.waitForResponse('**/access/my-permissions');
	await page.reload();
	await answered;
	await expect(labels.getByRole('row').filter({ hasText: 'pii' })).toBeVisible();
	await expect(offered).toHaveCount(0);
	await expect(note).toHaveCount(0);
	await seed(page, { [PERMISSIONS]: { status: 503, body: { detail: 'openfga down' } } });
	await page.reload();
	await expect(note).toContainText('openfga down');
	await expect(offered).toHaveCount(0);
});

test('a define the catalog refuses for want of project-admin access says so', async ({ page }) => {
	await seed(page, {
		'GET /management/v1/projects/acme': DETAIL,
		'POST /management/v1/access/my-permissions': {
			results: [{ kind: 'project', id: 'acme', permissions: { can_administer: true } }],
		},
		'POST /management/v1/projects/acme/labels/define': {
			status: 403,
			body: { detail: 'user:alice lacks can_administer on project:acme' },
		},
	});
	await page.goto('/projects/acme');
	const form = page.getByTestId('project-labels').getByRole('form', { name: 'Define a label' });
	await form.getByLabel('Label name').fill('pii');
	await form.getByRole('button', { name: 'Define label' }).click();
	await expect(page.getByTestId('project-labels').getByRole('alert')).toHaveText(
		'You may not change the labels of this project: only an admin of the project may.',
	);
});

test('a project’s Access page says who can do what on it, and gives and takes back its own levels', async ({
	page,
}) => {
	const ACCESS = '/management/v1/projects/acme/access';
	const ADMIN = { source: 'user:dex~alice', target: 'project:acme', relation: 'admin' };
	const change = { object: 'project:acme', user: 'user:dex~bob', relation: 'describer' };
	await seed(page, {
		'GET /management/v1/projects/acme': DETAIL,
		[`POST ${ACCESS}/list`]: {
			object: 'project:acme',
			grants: ['can_list_roles', 'can_administer', 'can_grant_describer'].map((relation) => ({
				relation,
				users: ['user:dex~alice'],
			})),
		},
		[`POST ${ACCESS}/graph`]: accessGraph('project:acme', [ADMIN]),
		[`POST ${ACCESS}/my-permissions`]: {
			object: 'project:acme',
			subject: 'user:dex~alice',
			permissions: Object.fromEntries(
				[
					'can_grant_admin',
					'can_grant_member',
					'can_grant_describer',
					'can_grant_modifier',
					'can_grant_security_admin',
					'can_grant_role_creator',
					'can_grant_decider',
					'can_revoke_grant',
				].map((action) => [action, true]),
			),
		},
		[`POST ${ACCESS}/grant`]: { ...change, granted: true, changed: true },
		[`POST ${ACCESS}/revoke`]: { ...change, granted: false, changed: true },
	});
	await page.goto('/projects/acme/access');
	await expect(page.getByRole('heading', { name: 'Access', level: 1 })).toBeVisible();
	const people = peopleOn(page, 'project');
	await expectPerson(people, 'dex~alice', {
		can: ['See', 'Read', 'Write', 'Manage', 'Maintain', 'Give access'],
		through: 'Admin of this project',
	});

	// Its admins and members are given at its Members page.
	await page.getByRole('button', { name: 'Give access', exact: true }).click();
	const dialog = page.getByRole('dialog');
	await expect(dialog.locator('[data-slot="radio-group"] label')).toHaveText([
		/^\s*Describer/,
		/^\s*Modifier/,
		/^\s*Security admin \(security_admin\)/,
		/^\s*Role creator \(role_creator\)/,
		/^\s*Decider/,
	]);
	await dialog.getByRole('button', { name: 'Cancel' }).click();
	await expect(dialog).toHaveCount(0);

	await seed(page, {
		[`POST ${ACCESS}/graph`]: accessGraph('project:acme', [
			ADMIN,
			{ source: 'user:dex~bob', target: 'project:acme', relation: 'describer' },
		]),
	});
	await giveAccess(page, { who: 'dex~bob', level: 'Describer' });
	await expectPerson(people, 'dex~bob', { can: ['See'], through: 'Describer of this project' });
	expect(await postsTo(page, token, `${ACCESS}/grant`)).toEqual([
		{ user: 'dex~bob', relation: 'describer' },
	]);

	await takeBack(page, people, {
		who: 'dex~bob',
		level: 'describer',
		on: 'project acme',
		says: 'They can no longer see this project. What they hold on something in it stays.',
	});
	await expect(page.getByTestId('access-outcome')).toHaveText(
		'dex~bob is no longer a describer of this project.',
	);
	expect(await postsTo(page, token, `${ACCESS}/revoke`)).toEqual([
		{ user: 'dex~bob', relation: 'describer' },
	]);
});
