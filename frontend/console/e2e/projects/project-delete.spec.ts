import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { calls, seed as seedFor } from '../mock-client';

// Deleting a project. The catalog refuses while the project has warehouses and offers no cascade, so the dialog must link
// to each warehouse.

/** The catalog's 409 for a project with warehouses. The links come from `holds`. */
const HELD_BY_WAREHOUSES = {
	status: 409,
	body: {
		type: 'https://lance.org/problems/containerholdserror',
		title: 'ContainerHoldsError',
		status: 409,
		code: 3,
		holds: ['acme-gold', 'acme-wh'],
		detail:
			"project 'acme' still holds 2 warehouse(s): acme-gold, acme-wh. Delete each one first — " +
			'DELETE /management/v1/warehouses/{id} (its own bucket purge is a separate opt-in) — then delete the ' +
			'project. There is deliberately no cascade here: retiring a tenant must never be able to ' +
			'destroy its buckets transitively in one request.',
	},
};

/** The catalog's 409 for a protected project, which `force` overrides. */
const PROTECTED = {
	status: 409,
	body: {
		type: 'https://lance.org/problems/protectedcontainererror',
		title: 'ProtectedContainerError',
		status: 409,
		code: 3,
		detail:
			"project 'acme' is protected against deletion. Pass force=true to override (protection only " +
			'— the same authorization is still required), or clear the flag first.',
	},
};

const EMPTY_PROJECT = { project: 'acme', warehouses: [], admins: ['user:alice'] };

let token: string;

const seed = (page: Page, routes: Record<string, unknown>): Promise<void> =>
	seedFor(page, token, routes);

/** The deletes sent, with their query. */
const deletePaths = async (page: Page): Promise<string[]> =>
	(await calls(page, token)).filter((c) => c.method === 'DELETE').map((c) => c.path);

async function openDeleteDialog(page: Page, project: string) {
	await page.goto(`/projects/${project}`);
	await page.getByRole('button', { name: 'Delete project' }).click();
	const dialog = page.getByRole('alertdialog');
	await expect(dialog).toBeVisible();
	return dialog;
}

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await seed(page, { 'GET /management/v1/me': ME_ADMIN });
});

test('a 409 names the blocking warehouses and renders each as a link to its catalog page', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/projects/acme': {
			project: 'acme',
			warehouses: [
				{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' },
				{ id: 'acme-gold', bucket: 'gold-bucket', status: 'active' },
			],
			admins: ['user:alice'],
		},
		'DELETE /management/v1/projects/acme': HELD_BY_WAREHOUSES,
	});
	const dialog = await openDeleteDialog(page, 'acme');
	await dialog.getByRole('button', { name: 'Delete acme' }).click();

	for (const id of ['acme-gold', 'acme-wh']) {
		const link = dialog.locator(`a[href="/projects/acme/warehouses/${id}"]`);
		await expect(link).toBeVisible();
	}
	await expect(dialog).toContainText('There is deliberately no cascade here');
	await expect(dialog.getByRole('button', { name: 'Delete acme' })).toBeDisabled();
	// `force` overrides the protection only, so this refusal must not offer it.
	await expect(dialog.getByLabel('Override deletion protection')).toHaveCount(0);
	expect(await deletePaths(page)).toEqual(['/management/v1/projects/acme']);
});

test('a successful delete toasts the response’s grant count and lands back on the gallery', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/projects/acme': EMPTY_PROJECT,
		'DELETE /management/v1/projects/acme': { project: 'acme', tuples_revoked: 4 },
		// Read after the delete.
		'GET /management/v1/projects': { projects: [{ project: 'beta', warehouses: [], admins: [] }] },
	});
	const dialog = await openDeleteDialog(page, 'acme');
	await dialog.getByRole('button', { name: 'Delete acme' }).click();

	// The number is the answer's `tuples_revoked`.
	await expect(page.getByText('Project acme retired — 4 grants revoked.')).toBeVisible();
	await expect(page).toHaveURL(/\/projects$/);
	await expect(page.getByRole('heading', { name: 'Projects', exact: true })).toBeVisible();
	await expect(page.locator('a[href="/projects/acme"]')).toHaveCount(0);
});

test('force is offered ONLY for a protected project, and rides the wire as ?force=true', async ({
	page,
}) => {
	// The first delete is refused and the one with `force` succeeds.
	await seed(page, {
		'GET /management/v1/projects/acme': EMPTY_PROJECT,
		'DELETE /management/v1/projects/acme': PROTECTED,
		'DELETE /management/v1/projects/acme?force=true': { project: 'acme', tuples_revoked: 1 },
	});
	const dialog = await openDeleteDialog(page, 'acme');
	await expect(dialog.getByLabel('Override deletion protection')).toHaveCount(0);

	await dialog.getByRole('button', { name: 'Delete acme' }).click();
	await expect(dialog).toContainText('is protected against deletion');
	const override = dialog.getByLabel('Override deletion protection');
	await expect(override).toBeVisible();
	await expect(dialog).toContainText('never authorization');
	await override.check();

	await dialog.getByRole('button', { name: 'Force delete acme' }).click();
	await expect(page.getByText('Project acme retired — 1 grant revoked.')).toBeVisible();
	expect(await deletePaths(page)).toEqual([
		'/management/v1/projects/acme',
		'/management/v1/projects/acme?force=true',
	]);
});

test('a refusal does not outlive the dialog it was made in', async ({ page }) => {
	// The refusal disables the button, so if it stayed, the project could not be deleted after its warehouses were.
	await seed(page, {
		'GET /management/v1/projects/acme': {
			project: 'acme',
			warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
			admins: ['user:alice'],
		},
		'DELETE /management/v1/projects/acme': HELD_BY_WAREHOUSES,
	});
	const dialog = await openDeleteDialog(page, 'acme');
	await dialog.getByRole('button', { name: 'Delete acme' }).click();
	await expect(dialog.locator('a[href="/projects/acme/warehouses/acme-wh"]')).toBeVisible();

	await dialog.getByRole('button', { name: 'Close' }).click();
	await expect(dialog).toBeHidden();

	await page.getByRole('button', { name: 'Delete project' }).click();
	const reopened = page.getByRole('alertdialog');
	await expect(reopened).toBeVisible();
	await expect(reopened.locator('a[href^="/projects/acme/warehouses/"]')).toHaveCount(0);
	await expect(reopened.getByRole('button', { name: 'Delete acme' })).toBeEnabled();
});

test('a force opt-in does not survive the dialog it was made in', async ({ page }) => {
	await seed(page, {
		'GET /management/v1/projects/acme': EMPTY_PROJECT,
		'DELETE /management/v1/projects/acme': PROTECTED,
		'DELETE /management/v1/projects/acme?force=true': { project: 'acme', tuples_revoked: 1 },
	});
	const dialog = await openDeleteDialog(page, 'acme');
	await dialog.getByRole('button', { name: 'Delete acme' }).click();
	await expect(dialog).toContainText('is protected against deletion');
	await dialog.getByLabel('Override deletion protection').check();

	await dialog.getByRole('button', { name: 'Cancel' }).click();
	await expect(dialog).toBeHidden();

	// An override chosen in a dialog that was cancelled must not still be chosen.
	await page.getByRole('button', { name: 'Delete project' }).click();
	const reopened = page.getByRole('alertdialog');
	await expect(reopened).toBeVisible();
	await expect(reopened.getByLabel('Override deletion protection')).toHaveCount(0);
	await expect(reopened.getByRole('button', { name: 'Force delete acme' })).toHaveCount(0);

	await reopened.getByRole('button', { name: 'Delete acme' }).click();
	await expect(reopened).toContainText('is protected against deletion');
	expect(await deletePaths(page)).toEqual([
		'/management/v1/projects/acme',
		'/management/v1/projects/acme',
	]);
});

test('a 404 is rendered as the no-oracle refusal it is, not as "deleted"', async ({ page }) => {
	// The catalog answers 404 for a project that does not exist and for one that is not the caller's, so that nobody can
	// find out which projects exist. The page must not guess which of the two it was.
	await seed(page, {
		'GET /management/v1/projects/acme': EMPTY_PROJECT,
		'DELETE /management/v1/projects/acme': {
			status: 404,
			body: { detail: 'project not found: acme' },
		},
	});
	const dialog = await openDeleteDialog(page, 'acme');
	await dialog.getByRole('button', { name: 'Delete acme' }).click();

	await expect(dialog).toContainText('either no longer exists or you do not administer it');
	await expect(dialog).toContainText('project not found: acme');
	await expect(page).toHaveURL(/\/projects\/acme$/);
	await expect(page.getByText(/retired —/)).toHaveCount(0);
});

test('a project git declares says so, and offers neither its delete nor its policy', async ({
	page,
}) => {
	// The catalog refuses its admins both.
	await seed(page, {
		'GET /management/v1/projects/acme': { ...EMPTY_PROJECT, managed_by: 'git' },
		'GET /management/v1/projects/acme/policies': {
			project: 'acme',
			buckets: [],
			warehouses: [],
			policies: [],
		},
	});
	await page.goto('/projects/acme');
	await expect(page.getByText('Git declares this project, so the catalog takes')).toBeVisible();
	await expect(page.getByRole('button', { name: 'Set policy' })).toHaveCount(0);
	await expect(page.getByRole('main').getByText(/^Declared in git/)).toBeVisible();
	const del = page.getByRole('button', { name: 'Delete project' });
	await expect(del).toBeDisabled();
	await expect(del).toHaveAccessibleDescription(/changed in git, by its lakehouse resource/i);
	expect(await deletePaths(page)).toEqual([]);
});
