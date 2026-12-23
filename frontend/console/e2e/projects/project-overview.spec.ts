import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { postsTo, seed as seedFor } from '../mock-client';
import { MOCK_CATALOG } from '../ports';
import { contrastRatios } from '../contrast';
import { pasteSubject } from '../principal-field';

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
	await expect(page.getByRole('link', { name: /^namespace gold/ })).toBeVisible();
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

test('the hierarchy graph is drawn whole inside its box at a readable zoom, under the admins, at a desktop and a phone width', async ({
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
	for (const viewport of [
		{ width: 1440, height: 900 },
		{ width: 390, height: 844 },
	]) {
		await page.setViewportSize(viewport);
		await page.goto('/projects/acme');
		await expect(page.locator('[data-slot="hierarchy-node"]', { hasText: 'notes_b' })).toHaveCount(
			1,
		);
		// Visible without scrolling.
		for (const heading of ['Admins']) {
			const box = await page.getByRole('heading', { name: heading, exact: true }).boundingBox();
			expect(box, `${heading} at ${viewport.width}px`).not.toBeNull();
			expect(box!.y + box!.height, `${heading} at ${viewport.width}px`).toBeLessThanOrEqual(
				viewport.height,
			);
		}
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
				{ message: `drawn outside the box at ${viewport.width}px` },
			)
			.toEqual([]);
		// The names must stay readable, so the graph may not be made much smaller to fit.
		const zoom = await page
			.locator('[data-slot="project-hierarchy"] .svelte-flow__viewport')
			.evaluate((el) => new DOMMatrixReadOnly(getComputedStyle(el).transform).a);
		test.info().annotations.push({ type: 'zoom', description: `${viewport.width}px: ${zoom}` });
		if (viewport.width === 1440) expect(zoom, 'zoom at 1440px').toBeGreaterThanOrEqual(0.8);
	}
});

test('each warehouse the hierarchy draws links to its catalog page', async ({ page }) => {
	await seed(page, { 'GET /management/v1/projects/acme': DETAIL });
	await page.goto('/projects/acme');
	for (const id of ['acme-wh', 'acme-gold']) {
		const node = page.locator('[data-slot="hierarchy-node"]', { hasText: id });
		await expect(node).toHaveAttribute('href', `/projects/acme/warehouses/${id}`);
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
	await expect(
		page.getByTestId('project-not-visible').locator('code', { hasText: 'secret' }),
	).toBeVisible();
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
		"project 'acme' already defines a label named 'pii'",
	);
	await rename.getByLabel('New name').fill('secrecy');
	await rename.getByRole('button', { name: 'Rename label' }).click();
	await expect(rename).toHaveCount(0);
	await expect(labels.getByRole('row').filter({ hasText: 'secrecy' })).toContainText(
		'internal, restricted',
	);
	await expect(row).toHaveCount(0);
});

test('a label still attached is not deleted, and the catalog’s reason is said', async ({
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
	await expect(labels.getByRole('alert')).toHaveText("label 'pii' is still attached to 1 object");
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
		'Denied: defining a label needs project-admin access (can_administer).',
	);
});

test('a project admin reviews, grants and revokes access on the project’s Access page', async ({
	page,
}) => {
	const grant = { object: 'project:acme', user: 'dex~bob', relation: 'describer' };
	await seed(page, {
		'GET /management/v1/projects/acme': DETAIL,
		'POST /management/v1/projects/acme/access/list': {
			object: 'project:acme',
			grants: [
				{ relation: 'can_read_assignments', users: ['user:e2e'] },
				{ relation: 'can_decide_access', users: [] },
			],
		},
		'POST /management/v1/projects/acme/access/my-permissions': {
			object: 'project:acme',
			subject: 'user:e2e',
			permissions: { can_grant_describer: true, can_revoke_grant: true },
		},
		'POST /management/v1/projects/acme/access/grant': { ...grant, granted: true, changed: true },
		'POST /management/v1/projects/acme/access/revoke': { ...grant, granted: false, changed: true },
	});
	await page.goto('/projects/acme/access');
	await expect(page.getByRole('heading', { name: 'Access', level: 1 })).toBeVisible();
	const access = page.locator('#main-content');
	await access.getByRole('button', { name: /^Who can do each action/ }).click();
	await expect(access.getByRole('row').filter({ hasText: 'can_read_assignments' })).toContainText(
		'e2e',
	);

	await pasteSubject(page, access, 'Grant to', 'dex~bob');
	await access.getByLabel('Access level to grant').click();
	// A project takes no other levels.
	await expect(page.getByRole('option')).toHaveText([
		/^describer/,
		/^modifier: may read, write, change and drop everything in the project’s warehouses, not/,
		/^security_admin: may manage the project’s roles/,
		/^role_creator: may make roles/,
		/^decider/,
	]);
	await page.getByRole('option', { name: /^describer/ }).click();
	await access.getByRole('button', { name: 'Grant', exact: true }).click();
	await expect(access.getByTestId('grant-result')).toHaveText('describer granted to dex~bob.');
	expect(await postsTo(page, token, '/management/v1/projects/acme/access/grant')).toEqual([
		{ user: 'dex~bob', relation: 'describer' },
	]);

	await access.getByRole('button', { name: 'Revoke', exact: true }).click();
	const question = page.getByRole('alertdialog', { name: 'Revoke describer on project acme?' });
	await question.getByRole('button', { name: 'Revoke' }).click();
	await expect(access.getByTestId('grant-result')).toHaveText('describer revoked from dex~bob.');
	expect(await postsTo(page, token, '/management/v1/projects/acme/access/revoke')).toEqual([
		{ user: 'dex~bob', relation: 'describer' },
	]);
});
