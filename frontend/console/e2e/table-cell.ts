import type { Locator, Page } from '@playwright/test';

/** The cell of `row` in the column with the heading `header`. `row` is a text in the row or an element inside it. */
export async function cellUnder(
	page: Page,
	row: string | Locator,
	header: string,
): Promise<Locator> {
	const table = page
		.getByRole('table')
		.filter({ has: page.getByRole('columnheader', { name: header, exact: true }) });
	await table.waitFor();
	const headers = (await table.getByRole('columnheader').allInnerTexts()).map((h) =>
		h.trim().toLowerCase(),
	);
	const column = headers.indexOf(header.toLowerCase());
	if (column < 0) throw new Error(`no column headed "${header}": ${headers.join(', ')}`);
	const rows = table.locator('tr');
	return (typeof row === 'string' ? rows.filter({ hasText: row }) : rows.filter({ has: row }))
		.getByRole('cell')
		.nth(column);
}
