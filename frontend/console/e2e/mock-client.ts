import type { Page } from '@playwright/test';
import { MOCK_CATALOG } from './ports';

export type MockCall = { method: string; path: string; body: unknown };

/** Sets the mock's answers for a bearer, by "METHOD /path": a body, or `{status, body}`. */
export async function seed(
	page: Page,
	token: string,
	routes: Record<string, unknown>,
): Promise<void> {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
}

/** The writes the mock received from this bearer, oldest first. */
export async function calls(page: Page, token: string): Promise<MockCall[]> {
	const res = await page.request.get(`${MOCK_CATALOG}/__mock/calls`, {
		headers: { authorization: `Bearer ${token}` },
	});
	return ((await res.json()) as { calls: MockCall[] }).calls;
}

export async function postsTo(page: Page, token: string, path: string): Promise<unknown[]> {
	return (await calls(page, token))
		.filter((c) => c.method === 'POST' && c.path === path)
		.map((c) => c.body);
}
