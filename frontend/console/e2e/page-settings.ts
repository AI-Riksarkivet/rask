import type { Locator, Page } from '@playwright/test';

/** Opens an item of the Settings menu at the head of an object's page. The answer is its side panel. */
export async function openSettings(page: Page, item: string): Promise<Locator> {
	await page.getByRole('button', { name: 'Settings', exact: true }).click();
	await page.getByRole('menuitem', { name: `${item}…`, exact: true }).click();
	const panel = page.getByRole('dialog', { name: item, exact: true });
	await panel.waitFor();
	return panel;
}
