import { expect, type Locator, type Page } from '@playwright/test';

/** Types an id into the person picker (`#lib/people/PrincipalField.svelte`) and picks its "Use …" row. */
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
