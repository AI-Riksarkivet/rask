import type { Page, Route } from '@playwright/test';

const DOORS = '**/api/catalog/**';

const unavailable = (route: Route): Promise<void> =>
	route.fulfill({
		status: 503,
		contentType: 'application/problem+json',
		body: JSON.stringify({ detail: 'Service Unavailable' }),
	});

/** Has every door of the catalog answer 503, as during an outage of its database. */
export async function catalogDown(page: Page): Promise<void> {
	await page.route(DOORS, unavailable);
}

export async function catalogUp(page: Page): Promise<void> {
	await page.unroute(DOORS, unavailable);
}
