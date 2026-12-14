import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { postsTo, seed as seedFor } from '../mock-client';
import { MOCK_CATALOG } from '../ports';
import { contrastRatios } from '../contrast';
import { pasteSubject } from '../principal-field';

// `/projects/<p>` — ONE project's Overview, the place a reader is in (ADR 0236): the project is the
// TOP of the hierarchy and every page below it is under its path. Its read is a `query` running in the browser, so the catalog answer is seeded
// on the mock rather than `page.route`d.
//
// The drill-down goes DOWN a rung at the project→warehouse step: every warehouse the hierarchy draws
// links to its `/projects/acme/warehouses/<id>` page, which this file pins.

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

	// The Warehouses tab lists the warehouses with their controls, and the hierarchy and the sidebar's
	// tree draw them: the summary prints no second list of the same rows.
	await expect(page.getByRole('heading', { name: 'Warehouses', exact: true })).toHaveCount(0);

	// The effective admins: a person by their principal key, what a grant names, and a userset
	// (`role:<id>#assignee`) whole — a real grant that must not be flattened into a plain user.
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
	// Each mode as a person picks it, through the account menu: the canvas follows the appearance, so
	// flipping the class on <html> alone is not what a reader does.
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
	// The two passes measured the two modes, not one mode twice.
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
		// The project's summary is on the first screen.
		for (const heading of ['Admins']) {
			const box = await page.getByRole('heading', { name: heading, exact: true }).boundingBox();
			expect(box, `${heading} at ${viewport.width}px`).not.toBeNull();
			expect(box!.y + box!.height, `${heading} at ${viewport.width}px`).toBeLessThanOrEqual(
				viewport.height,
			);
		}
		// Every node and every edge lies inside the graph's box once the view has framed it.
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
		// …at a zoom a label reads at: near its natural size at a desktop width, never fitted by
		// shrinking the whole fan-out. A phone draws it smaller; the zoom it gets is recorded.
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
	// The trail starts at the project: the project IS this page.
	const crumbs = page.getByRole('navigation', { name: 'Breadcrumb' }).locator('li');
	await expect(crumbs).toHaveText(['acme']);
});

test('a project the reader cannot see reads as missing or not theirs, never as an empty project', async ({
	page,
}) => {
	// The catalog answers a non-member exactly as it answers a missing project: 404, code 1.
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
	// Nothing is read for a project that is not there: no policies, no events.
	expect(sent.filter((p) => p.endsWith('/projects/secret/policies'))).toEqual([]);
	expect(sent.filter((p) => p.endsWith('/management/v1/events'))).toEqual([]);
	await expect(
		page.getByTestId('project-not-visible').locator('code', { hasText: 'secret' }),
	).toBeVisible();
	// An honest answer, not a project that looks like it has nothing in it.
	await expect(page.getByRole('heading', { name: 'Admins' })).toHaveCount(0);
});

test('a visit to a project reads the project once', async ({ page }) => {
	await seed(page, { 'GET /management/v1/projects/acme': DETAIL });
	const reads: string[] = [];
	page.on('request', (req) => {
		if (new URL(req.url()).pathname.endsWith('/management/v1/projects/acme')) reads.push(req.url());
	});
	await page.goto('/projects/acme');
	// The latest commits are the page's last read, made after the project's; the sidebar's tree reads
	// the same answer rather than asking again.
	await expect(page.getByTestId('project-commits')).toBeVisible();
	await expect(
		page.getByTestId('project-tree').getByRole('treeitem', { name: 'acme-wh' }),
	).toBeVisible();
	expect(reads).toHaveLength(1);
});

test('a project admin defines a label on the project page, and evolves it', async ({ page }) => {
	await seed(page, { 'GET /management/v1/projects/acme': DETAIL });
	await page.goto('/projects/acme');
	const labels = page.getByTestId('project-labels');
	await expect(labels).toContainText('This project defines no label yet.');

	const form = labels.getByRole('form', { name: 'Define a label' });
	await form.getByLabel('Label name').fill('sensitivity');
	await form.getByLabel('Label kind').click();
	await page.getByRole('option', { name: 'one of a list' }).click();
	// Nothing to submit until the label says what it applies to and what values it allows.
	await expect(form.getByRole('button', { name: 'Define label' })).toBeDisabled();
	await form.getByLabel('Allowed values').fill('internal, restricted');
	await form.getByLabel('Label description').fill('How tightly the data is held');
	await form.getByRole('button', { name: 'Define label' }).click();

	const row = labels.getByRole('row').filter({ hasText: 'sensitivity' });
	await expect(row).toContainText('one of a list');
	await expect(row).toContainText('tables');
	await expect(row).toContainText('internal, restricted');
	await expect(row).toContainText('How tightly the data is held');

	// Evolving it may only grow it: the kind is fixed, and it may now apply to namespaces too.
	await row.getByRole('button', { name: 'Evolve label sensitivity' }).click();
	const evolve = labels.getByRole('form', { name: 'Evolve label sensitivity' });
	await expect(evolve.getByLabel('Label kind')).toBeDisabled();
	await evolve.getByRole('checkbox', { name: 'namespaces' }).click();
	await evolve.getByRole('button', { name: 'Save label' }).click();
	await expect(row).toContainText('namespaces, tables');
});

test('a label still attached is not deleted, and the catalog’s reason is said', async ({
	page,
}) => {
	await seed(page, { 'GET /management/v1/projects/acme': DETAIL });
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
});

test('a define the catalog refuses for want of project-admin access says so', async ({ page }) => {
	await seed(page, {
		'GET /management/v1/projects/acme': DETAIL,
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
	// Exactly the rungs the project's grant door takes.
	await expect(page.getByRole('option')).toHaveText([/^describer/, /^modifier/, /^decider/]);
	await page.getByRole('option', { name: /^describer/ }).click();
	await access.getByRole('button', { name: 'Grant', exact: true }).click();
	await expect(access.getByTestId('grant-result')).toHaveText('describer granted to dex~bob.');
	expect(await postsTo(page, token, '/management/v1/projects/acme/access/grant')).toEqual([
		{ user: 'dex~bob', relation: 'describer' },
	]);

	await access.getByRole('button', { name: 'Revoke', exact: true }).click();
	await expect(access.getByTestId('grant-result')).toHaveText('describer revoked from dex~bob.');
	expect(await postsTo(page, token, '/management/v1/projects/acme/access/revoke')).toEqual([
		{ user: 'dex~bob', relation: 'describer' },
	]);
});
