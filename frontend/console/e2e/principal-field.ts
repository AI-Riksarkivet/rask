import { expect, type Locator, type Page } from '@playwright/test';

/** Gives the console's person picker (`#lib/people/PrincipalField.svelte`, the design system's
 *  combobox) a pasted id: opens it, types the id, and takes the row that offers it as itself. */
export async function pasteSubject(
	page: Page,
	scope: Page | Locator,
	label: string,
	id: string,
): Promise<void> {
	const field = scope.getByRole('combobox', { name: label, exact: true });
	await field.click();
	await page.getByLabel(`${label}: search`).fill(id);
	await page.getByRole('option', { name: `Use ${id}`, exact: true }).click();
	await expect(field).toHaveText(id);
}
