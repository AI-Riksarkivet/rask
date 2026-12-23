import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { postsTo, seed as seedFor } from '../mock-client';
import { MOCK_CATALOG } from '../ports';
import { accessGraph, expectPerson, giveAccess, peopleOn, takeBack } from '../access-page';
import { openSettings } from '../page-settings';

// A project's Overview: where its tables are, its latest changes, and what its Settings hold.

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

test('the Overview shows where the tables are and what changed last, and keeps labels, maintenance and the delete in Settings', async ({
	page,
}) => {
	const counts = (tables: number, namespaces: number, children: [string, number, number][]) => ({
		tables,
		namespaces,
		children: children.map(([namespace, held, beneath]) => ({
			namespace,
			tables: held,
			namespaces: beneath,
		})),
	});
	const statistics = 'GET /management/v1/warehouses/acme-wh/statistics';
	await seed(page, {
		'GET /management/v1/projects/acme': DETAIL,
		// One table lies in a namespace that this reader may not see.
		[statistics]: counts(8, 5, [
			['acme-wh$raw', 6, 1],
			['acme-wh$gold', 1, 0],
			['acme-wh$silver', 0, 0],
		]),
		[`${statistics}?namespace=acme-wh%24raw`]: counts(6, 1, [['acme-wh$raw$eu', 4, 0]]),
		'GET /management/v1/projects/acme/commits?limit=200': {
			project: 'acme',
			complete: true,
			page_token: null,
			commits: [
				{
					table: 'acme-wh$raw$pages',
					uuid: 'uuid-of-pages',
					version: 2,
					operation: 'insert',
					author: 'user:dora',
					committed_at: '2023-05-10T14:00:00Z',
				},
			],
		},
	});
	await page.setViewportSize({ width: 1280, height: 800 });
	await page.goto('/projects/acme');
	const main = page.getByRole('main');
	const bars = main.getByRole('list', { name: 'Tables by namespace' }).getByRole('link');
	await expect(bars).toHaveText([
		/^\s*acme-wh › raw › eu\s+4\s*4 tables\s*$/,
		/^\s*acme-wh › raw\s+2\s*2 tables\s*$/,
		/^\s*acme-wh › gold\s+1\s*1 table\s*$/,
	]);
	await expect(bars.first()).toHaveAttribute(
		'href',
		'/projects/acme/namespaces/acme-wh%24raw%24eu',
	);
	const widths = await bars
		.locator('[data-slot="bar"]')
		.evaluateAll((all) => all.map((bar) => bar.getBoundingClientRect().width));
	expect(widths[1]! / widths[0]!).toBeCloseTo(0.5, 1);
	await expect(main.getByTestId('places-empty')).toHaveText('No table yet in acme-wh › silver.');
	await expect(main).toContainText('1 more table lies in namespaces you may not see.');
	// The other warehouse was not counted, so neither is the total.
	await expect(main.getByTestId('places-unread')).toContainText(
		'The tables of acme-gold could not',
	);
	await expect(main).toContainText('2 warehouses, at least 8 tables. Run by alice and');
	await expect(main.getByRole('link', { name: 'at least 8 tables' })).toHaveAttribute(
		'href',
		'/projects/acme/tables',
	);

	const changes = main.getByRole('list', { name: 'Latest changes' });
	await expect(changes).toContainText('dora added rows to acme-wh › raw › pages');
	const [places, latest] = await Promise.all([bars.first().boundingBox(), changes.boundingBox()]);
	expect(latest!.x, 'the changes stand beside the bars').toBeGreaterThan(places!.x + places!.width);

	await expect(main.getByTestId('project-labels')).toHaveCount(0);
	await expect(main.getByRole('button', { name: /policy|Delete/ })).toHaveCount(0);
	await main.getByRole('button', { name: 'Settings' }).click();
	await expect(page.getByRole('menuitem')).toHaveText([
		'Labels…',
		'Maintenance…',
		'Protect or delete…',
	]);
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
	// The page must not look like a project without admins or tables.
	await expect(page.getByRole('main').getByRole('heading', { level: 2 })).toHaveCount(0);
	// The menu offers no page of a project that cannot be opened.
	await expect(page.getByTestId('project-switcher')).toHaveAccessibleName('Choose a project');
	const menu = page.getByRole('navigation', { name: 'Pages' });
	await expect(menu.getByRole('link', { name: 'Workbench' })).toBeVisible();
	await expect(menu.locator('a[href*="/projects/secret"]')).toHaveCount(0);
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

test('a project admin defines a label in the project’s Settings, evolves it and renames it', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/projects/acme': DETAIL,
		'POST /management/v1/access/my-permissions': {
			results: [{ kind: 'project', id: 'acme', permissions: { can_administer: true } }],
		},
	});
	await page.goto('/projects/acme');
	const labels = await openSettings(page, 'Labels');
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
	const labels = await openSettings(page, 'Labels');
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

	// Whoever may not administer the project is offered no Settings, and an unanswered question says so.
	const PERMISSIONS = 'POST /management/v1/access/my-permissions';
	const main = page.getByRole('main');
	const settings = main.getByRole('button', { name: 'Settings' });
	const refused = { kind: 'project', id: 'acme', permissions: { can_administer: false } };
	await seed(page, { [PERMISSIONS]: { results: [refused] } });
	await page.reload();
	await expect(main.getByTestId('project-labels-fact')).toHaveText('pii');
	await expect(settings).toHaveCount(0);
	await expect(page.getByTestId('out-of-date')).toHaveCount(0);
	await seed(page, { [PERMISSIONS]: { status: 503, body: { detail: 'openfga down' } } });
	await page.reload();
	await expect(page.getByTestId('out-of-date')).toContainText('Some of your rights');
	await expect(settings).toHaveCount(0);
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
	const labels = await openSettings(page, 'Labels');
	const form = labels.getByRole('form', { name: 'Define a label' });
	await form.getByLabel('Label name').fill('pii');
	await form.getByRole('button', { name: 'Define label' }).click();
	await expect(labels.getByRole('alert')).toHaveText(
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
