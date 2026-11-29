import { test, expect, type Page } from '@playwright/test';
import { ME_ADMIN, ME_MEMBER, signIn, TOKEN } from '../session';
import { seed as seedFor } from '../mock-client';

// The gallery's DEGRADE contract — the behaviour `#lib/gallery.ts` exists for and that nothing tested
// anywhere before this file. Memberships come from the frozen `/management/v1/me`; an estate admin ALSO gets the
// estate-wide listing through the console's `/api/catalog/management/v1/projects` pass-through; and when that listing
// fails, the caller still sees their own projects. "Degrade, never 500" is only a claim until a run
// proves the page still answers 200 with the right rows on the failing path.
//
// EVERY mount here is `/projects`. `/` used to render this same gallery, which is why some of these
// read the landing; the two-level ruling made `/` the estate's HOME (an insights scaffold) and left
// `/projects` as the list's only surface — so the membership empty state and the degrade paths
// belong here, where someone actually asks "where are my projects".

let token: string;

const seed = (page: Page, routes: Record<string, unknown>): Promise<void> =>
	seedFor(page, token, routes);

/** An estate admin who is also a member of two projects — memberships and the estate listing are
 *  different reads, and the fallback is exactly "the second one failed, show the first". */
const ME_ADMIN_WITH_MEMBERSHIPS = {
	...ME_ADMIN,
	projects: [
		{ project: 'acme', role: 'admin' as const },
		{ project: 'beta', role: 'member' as const },
	],
};

test.beforeEach(async ({ context }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}`;
	await signIn(context, { token });
});

test('a 403 on the estate listing degrades to the caller’s own memberships — never a 500', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': ME_ADMIN_WITH_MEMBERSHIPS,
		// estate_admin is `can_administer_estate`; the estate LISTING asks `can_list_all_projects`, so an identity
		// can hold the first and be refused the second. That is the fallback's real trigger.
		'GET /management/v1/projects': { status: 403, body: { detail: 'forbidden' } },
	});
	const res = await page.goto('/projects');
	// The failing upstream must not reach the user as a 500 or an error boundary…
	expect(res?.status()).toBe(200);
	await expect(page.getByRole('heading', { name: 'Projects', exact: true })).toBeVisible();
	// …and the rows are the membership-derived ones: role badges present, warehouse counts absent
	// (the listing is the only thing that knows them, and it refused).
	const acme = page.locator('a[href="/projects/acme"]');
	await expect(acme).toContainText('acme');
	await expect(acme).toContainText('admin');
	await expect(acme).not.toContainText('warehouse');
	const beta = page.locator('a[href="/projects/beta"]');
	await expect(beta).toContainText('beta');
	await expect(beta).toContainText('member');
});

test('an EMPTY estate listing still shows the caller’s memberships — the live bug', async ({
	page,
}) => {
	// `200 []` is not the same claim as "you belong to nothing": substituting the listing for the
	// membership list tells an estate admin with three memberships "You are not a member of any project
	// yet. Ask a project admin for access." while they hold admin on all three (observed on the running
	// cluster: /management/v1/me named acme/research/default, /management/v1/projects returned []).
	//
	// It is the LIVE shape, not a contrived one: the catalog derives its project registry from
	// registered WAREHOUSES, so a project that exists in authz but has no warehouse yet is absent from
	// the listing and present in the identity. The rule pinned here is the one that cannot produce
	// that outcome — you are never shown FEWER projects than you belong to.
	await seed(page, {
		'GET /management/v1/me': ME_ADMIN_WITH_MEMBERSHIPS,
		'GET /management/v1/projects': { projects: [] },
	});
	const res = await page.goto('/projects');
	expect(res?.status()).toBe(200);
	for (const [project, role] of [
		['acme', 'admin'],
		['beta', 'member'],
	] as const) {
		const card = page.locator(`a[href="/projects/${project}"]`);
		await expect(card).toContainText(project);
		await expect(card).toContainText(role);
	}
	// …and the empty state is NOT what she gets, which is the sentence that made this a bug report.
	await expect(page.getByText('You are not a member of any project yet')).toHaveCount(0);
});

test('the estate listing ADDS to memberships rather than replacing them', async ({ page }) => {
	// The merge, from the other side: the listing knows projects the caller does not belong to (and
	// the warehouse counts only it has), memberships cover what it has not caught up with. Neither
	// list may swallow the other, and a project in both must appear ONCE, carrying its role.
	await seed(page, {
		'GET /management/v1/me': ME_ADMIN_WITH_MEMBERSHIPS,
		'GET /management/v1/projects': {
			projects: [
				{ project: 'acme', warehouses: [{ id: 'acme-wh' }, { id: 'acme-gold' }] },
				{ project: 'someone-elses', warehouses: [] },
			],
		},
	});
	await page.goto('/projects');
	// From the listing, with its warehouse count, and still carrying HER role — not duplicated.
	const acme = page.locator('a[href="/projects/acme"]');
	await expect(acme).toHaveCount(1);
	await expect(acme).toContainText('admin');
	await expect(acme).toContainText('2 warehouses');
	// Listing-only: a project she can see as an admin but does not belong to — no role badge.
	await expect(page.locator('a[href="/projects/someone-elses"]')).toHaveCount(1);
	// Membership-only: absent from the listing, still hers.
	const beta = page.locator('a[href="/projects/beta"]');
	await expect(beta).toHaveCount(1);
	await expect(beta).toContainText('member');
});

test('an unreachable catalog degrades the same way — the memberships /management/v1/me already resolved', async ({
	page,
}) => {
	// No seed for `GET /management/v1/projects` at all → the mock answers 404, standing in for any non-ok listing.
	// The load's `res.ok` branch and its `catch` are the same fallback, and both must reach the user as
	// their projects rather than as an error.
	await seed(page, { 'GET /management/v1/me': ME_ADMIN_WITH_MEMBERSHIPS });
	const res = await page.goto('/projects');
	expect(res?.status()).toBe(200);
	await expect(page.locator('a[href="/projects/acme"]')).toContainText('admin');
	await expect(page.locator('a[href="/projects/beta"]')).toContainText('member');
});

test('a non-estate-admin never reads the estate listing at all', async ({ page }) => {
	// Seeded with a tenant bob is NOT a member of. If the listing were consulted for a non-estate-admin
	// it would leak straight onto his gallery, so its ABSENCE is the assertion.
	await seed(page, {
		'GET /management/v1/me': ME_MEMBER,
		'GET /management/v1/projects': {
			projects: [{ project: 'tenant-b', warehouses: [{ id: 'tenant-b-wh' }] }],
		},
	});
	await page.goto('/projects');
	await expect(page.locator('a[href="/projects/acme"]')).toContainText('member');
	await expect(page.locator('a[href="/projects/tenant-b"]')).toHaveCount(0);
});

test('/projects mounts the same gallery as / — one implementation, two surfaces', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': ME_ADMIN,
		'GET /management/v1/projects': {
			projects: [
				{ project: 'acme', warehouses: [{ id: 'acme-wh' }, { id: 'acme-gold' }] },
				{ project: 'beta', warehouses: [{ id: 'beta-wh' }] },
			],
		},
	});
	await page.goto('/projects');
	// Only the heading differs between the two mounts (`ProjectGallery`'s one prop).
	await expect(page.getByRole('heading', { name: 'Projects', exact: true })).toBeVisible();
	await expect(page.locator('a[href="/projects/acme"]')).toContainText('2 warehouses');
	// Singular/plural is the component's, not the route's — a second copy of this list is exactly what
	// the ruling deletes, so both counts are read on the surface that is supposed to be shared.
	await expect(page.locator('a[href="/projects/beta"]')).toContainText('1 warehouse');
	// The estate listing supplies no role for a project the admin is not a member of, so no badge.
	await expect(page.locator('a[href="/projects/acme"]')).not.toContainText('admin');
});

test('a slow estate listing does not hold the navigation: the page shows, its cards load', async ({
	page,
}) => {
	await seed(page, {
		'GET /management/v1/me': ME_ADMIN,
		'GET /management/v1/projects': {
			projects: [{ project: 'acme', warehouses: [{ id: 'acme-wh' }] }],
		},
	});
	// The listing answers only when the spec lets it, a catalog as slow as the reader likes. Slow from
	// the first page on: Home reads the same listing, and the gallery shares that read.
	let answer: () => void = () => {};
	const answered = new Promise<void>((resolve) => (answer = resolve));
	await page.route('**/api/catalog/management/v1/projects', async (route) => {
		await answered;
		await route.continue();
	});
	await page.goto('/');
	await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
	await page
		.getByRole('navigation', { name: 'Pages' })
		.getByRole('link', { name: 'Projects', exact: true })
		.click();
	// On the page at once, its cards loading, while the listing is still out.
	await expect(page.getByRole('heading', { name: 'Projects', exact: true })).toBeVisible();
	await expect(page).toHaveURL(/\/projects$/);
	await expect(page.getByTestId('gallery-loading')).toBeVisible();
	answer();
	await expect(page.locator('a[href="/projects/acme"]')).toContainText('1 warehouse');
	await expect(page.getByTestId('gallery-loading')).toHaveCount(0);
});
