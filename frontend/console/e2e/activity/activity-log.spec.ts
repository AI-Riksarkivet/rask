import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { seed } from '../mock-client';
import { openSettings } from '../page-settings';

// The bell lists the reader's own writes in this tab and how each ended. The test deletes a project: refused, then without a
// certain answer, then done.

/** The catalog's refusal to delete a protected project. */
const PROTECTED_DETAIL =
	"project 'acme' is protected against deletion. Pass force=true to override (protection only — the " +
	'same authorization is still required), or clear the flag first.';

const bell = (page: Page) => page.getByRole('button', { name: /^Activity/ });

test('the bell logs each write with its outcome, keeps it across a reload, and forgets it at sign-out', async ({
	context,
	page,
}, testInfo) => {
	const token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
	await seed(page, token, {
		'GET /management/v1/me': ME_ADMIN,
		'GET /management/v1/projects/acme': { project: 'acme', warehouses: [], admins: ['user:alice'] },
		'DELETE /management/v1/projects/acme': {
			status: 409,
			body: {
				type: 'https://lance.org/problems/protectedcontainererror',
				title: 'ProtectedContainerError',
				status: 409,
				code: 3,
				protected: 'acme',
				detail: PROTECTED_DETAIL,
			},
		},
		'GET /management/v1/projects': { projects: [] },
	});

	await page.goto('/projects/acme');
	await expect(bell(page)).toHaveAccessibleName('Activity');
	const settings = await openSettings(page, 'Protect or delete');
	await settings.getByRole('button', { name: 'Delete project' }).click();
	const dialog = page.getByRole('alertdialog');
	const submit = dialog.getByRole('button', { name: 'Delete project' });
	await dialog.getByLabel('Type acme to confirm').fill('acme');
	await submit.click();
	await expect(dialog.getByRole('alert')).toContainText('the project is protected');
	await seed(page, token, {
		'DELETE /management/v1/projects/acme': { status: 503, body: { detail: 'down' } },
	});
	await submit.click();
	await expect(dialog.getByRole('alert')).toContainText('Not confirmed');
	await seed(page, token, {
		'DELETE /management/v1/projects/acme': { project: 'acme', tuples_revoked: 1 },
	});
	await submit.click();
	await expect(page).toHaveURL(/\/projects$/);

	await expect(bell(page)).toHaveAccessibleName('Activity, 3 new');

	// A reload signs the reader in again. The log is kept per person, so it is still there.
	await page.reload();
	await expect(page.getByRole('heading', { name: 'Projects', exact: true })).toBeVisible();
	await expect(bell(page)).toHaveAccessibleName('Activity, 3 new');

	await bell(page).click();
	const panel = page.getByRole('dialog', { name: 'Activity' });
	const entries = panel.locator('[data-slot="activity-center-entry"]');
	await expect(entries).toHaveCount(3);
	// Newest first.
	await expect(entries.nth(0)).toContainText('Delete project acme');
	await expect(entries.nth(0)).toContainText('Succeeded');
	const time = entries.nth(0).locator('time');
	await expect(time).toHaveText(/^\d{2}:\d{2}$/);
	await expect(time).toHaveAttribute(
		'title',
		/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC([+-]\d{2}:\d{2})?$/,
	);
	await expect(entries.nth(1)).toContainText('Delete project acme');
	await expect(entries.nth(1)).toContainText('Not confirmed (HTTP 503)');
	await expect(entries.nth(2)).toContainText('Delete project acme');
	await expect(entries.nth(2)).toContainText('Failed (HTTP 409)');
	await expect(entries.nth(2)).toContainText(PROTECTED_DETAIL);
	await page.keyboard.press('Escape');
	// Opening the panel cleared the count.
	await expect(bell(page)).toHaveAccessibleName('Activity');

	await page.getByRole('button', { name: 'Account' }).click();
	await page.getByRole('menuitem', { name: 'Sign out' }).click();
	await expect(page.getByRole('heading', { name: 'Mock IdP signed out' })).toBeVisible();

	// Signing out erased the log.
	await page.goto('/projects');
	await expect(page.getByRole('heading', { name: 'Projects', exact: true })).toBeVisible();
	await bell(page).click();
	await expect(page.getByRole('dialog', { name: 'Activity' })).toContainText('Nothing yet');
});
