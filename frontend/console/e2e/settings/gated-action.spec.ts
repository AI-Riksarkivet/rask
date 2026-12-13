import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, signIn, TOKEN } from '../session';
import { seed as seedFor } from '../mock-client';

// #143 — "every gated action SHOWS disabled with its denial reason, never hidden."
//
// The estate violated the ruling in three distinct shapes, and this file exercises all three because
// fixing one and calling it done is how the other two survive: a nav ENTRY (the sidebar's Users & roles),
// an action BUTTON (the gallery's New project), and the ROUTE behind them (which answered 404).
//
// It also writes the screenshots the owner reviews. Those are evidence, not assertions — every shot
// sits next to the check it illustrates, so a silently-broken surface fails the run rather than
// producing a nice picture of the wrong thing.

let token: string;

const seed = (page: Page, routes: Record<string, unknown>): Promise<void> =>
	seedFor(page, token, routes);

const nav = (page: Page) => page.getByRole('navigation', { name: 'Pages' });
/** The rail the screenshots frame: the `Pages` landmark is `display: contents`, so it has no box. */
const rail = (page: Page) => page.locator('[data-slot="sidebar-inner"]');

const NON_ADMIN = { ...ME_ADMIN, estate_admin: false, can_create_project: false, projects: [] };
const SHOTS = 'e2e/__shots__';

test.beforeEach(async ({ context }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
});

test('the sidebar: an admin gets a live Users & roles, a non-admin gets it DISABLED', async ({
	page,
}) => {
	await seed(page, { 'GET /management/v1/me': ME_ADMIN });
	await page.goto('/projects');
	await expect(nav(page).getByRole('link', { name: 'Users & roles', exact: true })).toHaveAttribute(
		'href',
		'/settings/access',
	);
	await expect(
		nav(page).locator('[aria-disabled="true"]', { hasText: 'Users & roles' }),
	).toHaveCount(0);
	await rail(page).screenshot({ path: `${SHOTS}/143-sidebar-settings-admin.png` });

	// The SAME sidebar for a non-admin: the entry does not move and does not vanish, it goes inert.
	await seed(page, { 'GET /management/v1/me': NON_ADMIN });
	await page.goto('/projects');
	const denied = nav(page).locator('[aria-disabled="true"]', { hasText: 'Users & roles' });
	await expect(denied).toBeVisible();
	// Neither a link nor a button: it must not be clickable, reachable as a control, or paste-able.
	await expect(nav(page).getByRole('link', { name: 'Users & roles', exact: true })).toHaveCount(0);
	await expect(nav(page).getByRole('button', { name: 'Users & roles', exact: true })).toHaveCount(
		0,
	);
	// The reason says who may open it — the half that turns a dead end into a request someone can make.
	await expect(denied).toHaveAccessibleDescription('Only estate admins can open this.');
	await rail(page).screenshot({ path: `${SHOTS}/143-sidebar-settings-disabled.png` });
});

test('the disabled entry goes nowhere — shown, but not opened into', async ({ page }) => {
	// The fail-closed half, and the one a careless refactor loses: the entry reaches /settings/access,
	// the platform's tuple store, and showing it must hand out no way in.
	await seed(page, { 'GET /management/v1/me': NON_ADMIN });
	await page.goto('/projects');
	const denied = nav(page).locator('[aria-disabled="true"]', { hasText: 'Users & roles' });
	await denied.click({ force: true });
	await expect(page).toHaveURL(/\/projects$/);
	await expect(page.locator('a[href^="/settings"]')).toHaveCount(0);
});

test('the gallery: New project is SHOWN disabled to a non-admin, and does not fire', async ({
	page,
}) => {
	await seed(page, { 'GET /management/v1/me': NON_ADMIN });
	await page.goto('/projects');

	const gate = page.locator('[data-slot="gated-action"]');
	// The BUTTON is still rendered inside it. That is the ruling: the affordance is visible, so the
	// reader learns the capability exists and that THEY lack it — not that the product lacks it.
	const button = gate.getByRole('button', { name: /New project/ });
	await expect(button).toBeVisible();
	// The control itself says it is disabled, and its reason is its description (the design system's
	// GatedAction), so a screen reader hears both on the button.
	await expect(button).toHaveAttribute('aria-disabled', 'true');
	await expect(button).toHaveAccessibleDescription(
		'needs can_create_project on the estate root (an estate admin)',
	);
	// The keyboard reaches the reason too: focus opens the tooltip.
	await button.focus();
	await expect(page.getByRole('status').filter({ hasText: 'New project — needs' })).toBeVisible();
	await page.screenshot({ path: `${SHOTS}/143-gallery-nonadmin.png` });

	// …and it is inert. The capture-phase guard runs before the child's own onclick, so the create
	// dialog must not open. `force` because the control is deliberately not hit-testable.
	await button.click({ force: true });
	await expect(page.getByRole('dialog')).toHaveCount(0);
});

test('the gallery: an ADMIN gets the same button, live', async ({ page }) => {
	// The other side of the gate, and the reason `allowed` renders children untouched: an entitled
	// caller must not pay for the refused case with a wrapper that changes geometry or behaviour.
	await seed(page, { 'GET /management/v1/me': ME_ADMIN });
	await page.goto('/projects');
	await expect(page.locator('[data-slot="gated-action"]')).toHaveCount(0);
	await page.getByRole('button', { name: /New project/ }).click();
	await expect(page.getByRole('dialog')).toBeVisible();
	await page.screenshot({ path: `${SHOTS}/143-gallery-admin.png` });
});

test('the route: a non-admin is refused /settings/access WITH the reason, not a 404', async ({
	page,
}) => {
	// The sidebar is presentation: anyone can type the URL, so the route's own layout load refuses, and
	// every child of `/settings` inherits it. 403 naming the relation, never 404 (#143): the reader
	// learns which relation to ask for.
	await seed(page, { 'GET /management/v1/me': NON_ADMIN });
	await page.goto('/settings/access');
	await expect(page.getByText('HTTP 403', { exact: true })).toBeVisible();
	await expect(page.getByText('owner on the estate root', { exact: false })).toBeVisible();
	await page.screenshot({ path: `${SHOTS}/143-settings-403.png` });
	// The refusal is its own page: one h1 in words and its own title, worded as every estate-admin
	// area's refusal is, with the code small beneath.
	for (const [path, area] of [
		['/settings/access', 'Users & roles'],
		['/admin/events', 'Events'],
	] as const) {
		await page.goto(path);
		const heading = `You don’t have access to ${area}`;
		await expect(page.getByRole('heading', { level: 1 })).toHaveText(heading);
		await expect(page).toHaveTitle(`${heading} · rask`);
	}
});

test('an UNRESOLVED identity is refused /settings/access for a different reason than a non-admin', async ({
	page,
}) => {
	// Both are 403 (#143), so the MESSAGE is what tells a session or catalog problem from a missing
	// grant: conflating them sends someone hunting for a grant they do not need.
	await seed(page, {
		'GET /management/v1/me': { status: 503, body: { detail: 'catalog unavailable' } },
	});
	await page.goto('/settings/access');
	await expect(page.getByText('HTTP 403', { exact: true })).toBeVisible();
	await expect(page.getByText('could not be confirmed', { exact: false })).toBeVisible();
	await expect(page.getByText('owner on the estate root', { exact: false })).toHaveCount(0);
});
