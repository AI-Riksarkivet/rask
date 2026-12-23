import { test, expect, type Locator, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { calls, seed as seedFor } from '../mock-client';

// Deleting a project, for which its name is typed. The catalog refuses while the project has warehouses and offers no
// cascade, so the page offers no delete then, and the dialog links to each warehouse that the refusal names.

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
		protected: 'acme',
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

async function openDeleteDialog(page: Page) {
	await page.goto('/projects/acme');
	await page.getByRole('button', { name: 'Delete project' }).click();
	const dialog = page.getByRole('alertdialog', { name: 'Delete the project acme' });
	await expect(dialog).toBeVisible();
	return dialog;
}

const nameField = (dialog: Locator) => dialog.getByLabel('Type acme to confirm');
const submit = (dialog: Locator) => dialog.getByRole('button', { name: 'Delete project' });
const FORCE = 'Delete it although it is protected';

test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await seed(page, { 'GET /management/v1/me': ME_ADMIN });
});

test('a project that still has warehouses is not offered for deletion, and says why', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/projects/acme': {
			...EMPTY_PROJECT,
			warehouses: [
				{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' },
				{ id: 'acme-gold', bucket: 'gold-bucket', status: 'active' },
			],
		},
	});
	await page.goto('/projects/acme');
	const del = page.getByRole('button', { name: 'Delete project' });
	await expect(del).toBeDisabled();
	await expect(del).toHaveAccessibleDescription(
		'It still has 2 warehouses. Delete each of them first: a project is deleted only once it has none.',
	);
});

test('a refusal over warehouses links to each one, and does not outlive the dialog it was made in', async ({
	page,
}) => {
	// The warehouses were made after the page read the project.
	await seed(page, {
		'GET /management/v1/projects/acme': EMPTY_PROJECT,
		'DELETE /management/v1/projects/acme': HELD_BY_WAREHOUSES,
	});
	const dialog = await openDeleteDialog(page);
	await nameField(dialog).fill('acme');
	await submit(dialog).click();

	await expect(dialog.getByRole('alert')).toHaveText(
		'Not deleted: the project still has warehouses.',
	);
	const hold = dialog.getByTestId('delete-hold');
	await expect(hold).toHaveText('Delete these first: acme-gold and acme-wh.');
	for (const id of ['acme-gold', 'acme-wh'])
		await expect(hold.getByRole('link', { name: id })).toHaveAttribute(
			'href',
			`/projects/acme/warehouses/${id}`,
		);
	// `force` overrides the protection only, so this refusal must not offer it.
	await expect(dialog.getByRole('checkbox')).toHaveCount(0);
	expect(await deletePaths(page)).toEqual(['/management/v1/projects/acme']);

	await dialog.getByRole('button', { name: 'Cancel' }).click();
	await expect(dialog).toBeHidden();
	await page.getByRole('button', { name: 'Delete project' }).click();
	await expect(dialog).toBeVisible();
	await expect(hold).toHaveCount(0);
	await expect(dialog.getByRole('alert')).toHaveCount(0);
});

test('a delete waits for the project’s name, and lands back on the gallery', async ({ page }) => {
	await seed(page, {
		'GET /management/v1/projects/acme': EMPTY_PROJECT,
		'DELETE /management/v1/projects/acme': { project: 'acme', tuples_revoked: 4 },
		// Read after the delete.
		'GET /management/v1/projects': { projects: [{ project: 'beta', warehouses: [], admins: [] }] },
	});
	const dialog = await openDeleteDialog(page);
	await expect(submit(dialog)).toBeDisabled();
	await nameField(dialog).fill('acm');
	await expect(submit(dialog)).toBeDisabled();
	await nameField(dialog).fill('acme');
	await submit(dialog).click();

	await expect(page.getByText('Deleted the project acme', { exact: true })).toBeVisible();
	await expect(page).toHaveURL(/\/projects$/);
	await expect(page.getByRole('heading', { name: 'Projects', exact: true })).toBeVisible();
	await expect(page.locator('a[href="/projects/acme"]')).toHaveCount(0);
});

test('force is offered only once protection stopped the delete, and is sent as ?force=true', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/projects/acme': EMPTY_PROJECT,
		'DELETE /management/v1/projects/acme': PROTECTED,
		'DELETE /management/v1/projects/acme?force=true': { project: 'acme', tuples_revoked: 1 },
	});
	const dialog = await openDeleteDialog(page);
	const force = dialog.getByRole('checkbox', { name: FORCE });
	await expect(force).toHaveCount(0);

	await nameField(dialog).fill('acme');
	await submit(dialog).click();
	await expect(dialog.getByRole('alert')).toHaveText('Not deleted: the project is protected.');
	await force.check();

	await submit(dialog).click();
	await expect(page.getByText('Deleted the project acme', { exact: true })).toBeVisible();
	expect(await deletePaths(page)).toEqual([
		'/management/v1/projects/acme',
		'/management/v1/projects/acme?force=true',
	]);
});

test('a choice to force does not survive the dialog it was made in', async ({ page }) => {
	await seed(page, {
		'GET /management/v1/projects/acme': EMPTY_PROJECT,
		'DELETE /management/v1/projects/acme': PROTECTED,
		'DELETE /management/v1/projects/acme?force=true': { project: 'acme', tuples_revoked: 1 },
	});
	const dialog = await openDeleteDialog(page);
	await nameField(dialog).fill('acme');
	await submit(dialog).click();
	await dialog.getByRole('checkbox', { name: FORCE }).check();
	await dialog.getByRole('button', { name: 'Cancel' }).click();
	await expect(dialog).toBeHidden();

	await page.getByRole('button', { name: 'Delete project' }).click();
	await expect(submit(dialog)).toBeDisabled();
	await expect(dialog.getByRole('checkbox')).toHaveCount(0);
	await nameField(dialog).fill('acme');
	await submit(dialog).click();
	await expect(dialog.getByRole('alert')).toBeVisible();
	expect(await deletePaths(page)).toEqual([
		'/management/v1/projects/acme',
		'/management/v1/projects/acme',
	]);
});

test('a 404 says that the project is gone or not the reader’s to delete, never that it was deleted', async ({
	page,
}) => {
	// The catalog answers 404 for a project that does not exist and for one that is not the caller's, so that nobody can
	// find out which projects exist. The page must not guess which of the two it was.
	await seed(page, {
		'GET /management/v1/projects/acme': EMPTY_PROJECT,
		'DELETE /management/v1/projects/acme': {
			status: 404,
			body: { detail: 'project not found: acme' },
		},
	});
	const dialog = await openDeleteDialog(page);
	await nameField(dialog).fill('acme');
	await submit(dialog).click();

	await expect(dialog.getByRole('alert')).toHaveText(
		'Not deleted: the project is gone, or you may not delete it. Only an admin of it may.',
	);
	await expect(page).toHaveURL(/\/projects\/acme$/);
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
