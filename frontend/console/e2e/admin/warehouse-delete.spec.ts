import { test, expect, type Locator, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';
import { openSettings } from '../page-settings';
import { warehouse } from '../warehouse';

// Deleting a warehouse from its page, for which its name is typed. The first delete carries no option. `cascade` is
// offered only after the refusal that asks for it, and `purge_bucket` waits for the bucket's name as well. The success
// message must come from the answer, because the catalog can delete the warehouse and keep the bucket.
//
// Each seed names the full query, so a delete with other options gets the mock's 404.

const WAREHOUSE = warehouse('acme-wh', { bucket: 'acme-bucket' });
const PROJECT = {
	project: 'acme',
	warehouses: [{ id: 'acme-wh', bucket: 'acme-bucket', status: 'active' }],
	admins: [],
};

/** The catalog's words when the warehouse still holds namespaces. */
const BOUND_DETAIL =
	"warehouse 'acme-wh' still holds 2 namespace(s): acme-wh$bronze, acme-wh$silver. " +
	'Drop them first, or pass ?cascade=true to drop exactly those with the warehouse.';

/** The catalog's words when the warehouse is protected, a 409 as well. */
const PROTECTED_DETAIL = "warehouse 'acme-wh' is protected against deletion. Clear the flag first.";

/** The catalog repeats a problem's `detail` as `error`. */
const worded = (detail: string) => ({ detail, error: detail });

/** The problem's type tells the two refusals apart. `holds` lists the namespaces. */
const BOUND = {
	type: 'https://lance.org/problems/containerholdserror',
	title: 'ContainerHoldsError',
	status: 409,
	code: 3,
	holds: ['acme-wh$bronze', 'acme-wh$silver'],
	...worded(BOUND_DETAIL),
};
/** The dropped objects that can still be restored, which a cascade gives up. */
const IN_TRASH = {
	...BOUND,
	type: 'https://lance.org/problems/heldintrasherror',
	title: 'HeldInTrashError',
	holds: ['acme-wh$bronze$pages'],
	...worded(
		"warehouse 'acme-wh' still holds 1 dropped object(s) in its trash: acme-wh$bronze$pages. " +
			'Undrop them first, or pass ?cascade=true to end their recovery with the warehouse.',
	),
};
/** Destroyed tables whose files maintenance has yet to delete. No cascade lifts this refusal. */
const FILES_WAIT = {
	...BOUND,
	type: 'https://lance.org/problems/bytesawaitingpurgeerror',
	title: 'BytesAwaitingPurgeError',
	holds: ['acme-wh$bronze$scans'],
	...worded(
		"warehouse 'acme-wh' still holds the bytes of 1 destroyed table(s), which maintenance has yet to delete: " +
			'acme-wh$bronze$scans. Retry once they are gone, or pass ?purge_bucket=true to delete them with the bucket.',
	),
};
/** The catalog's answer to a delete that took nothing but the warehouse. */
const DELETED = {
	id: 'acme-wh',
	bucket: 'acme-bucket',
	namespaces_dropped: [],
	tables_removed: [],
	tuples_revoked: 2,
	bucket_missing: false,
	bucket_purged: false,
	objects_purged: 0,
};
/** What the dialog says of `BOUND`. */
const HELD = 'Not deleted: this warehouse is not empty.';
/** The consent to a cascade, for namespaces and for the trash. */
const CASCADE = /everything in them|Give up restoring/;
const PROTECTED = {
	type: 'https://lance.org/problems/protectedcontainererror',
	title: 'ProtectedContainerError',
	status: 409,
	code: 3,
	protected: 'acme-wh',
	detail: PROTECTED_DETAIL,
};
/** The refusal of a cascade over a protected table in the warehouse. */
const PROTECTED_INSIDE = {
	type: 'https://lance.org/problems/protectedtableerror',
	title: 'ProtectedTableError',
	status: 409,
	code: 3,
	protected: 'acme-wh$bronze$pages',
	detail: "table 'acme-wh$bronze$pages' is protected against deletion",
};
const PURGE = 'Delete its bucket too, for good';

let token: string;

/** Sets the mock's answers, by "METHOD /path": a body, or `{status, body}`. */
const seed = async (page: Page, routes: Record<string, unknown>): Promise<void> => {
	await page.request.post(`${MOCK_CATALOG}/__mock/seed`, { data: { bearer: token, routes } });
};

/** The requests this test's page made, oldest first. */
const calls = async (page: Page): Promise<{ method: string; path: string }[]> => {
	const res = await page.request.get(`${MOCK_CATALOG}/__mock/calls`, {
		headers: { authorization: `Bearer ${token}` },
	});
	return ((await res.json()) as { calls: { method: string; path: string }[] }).calls;
};

const deletePaths = async (page: Page): Promise<string[]> =>
	(await calls(page)).filter((c) => c.method === 'DELETE').map((c) => c.path);

// The bearer holds the retry number too: `testId` is the same for a retry, which would then find the deletes of the first
// attempt in the mock's list.
test.beforeEach(async ({ context, page }, testInfo) => {
	token = `${TOKEN.admin}:${testInfo.testId}:${testInfo.retry}`;
	await signIn(context, { token });
	await mockMe(page);
	await seed(page, {
		'GET /management/v1/warehouses': { warehouses: [WAREHOUSE] },
		'GET /management/v1/warehouses/acme-wh': WAREHOUSE,
		'GET /management/v1/projects/acme': PROJECT,
	});
});

async function openDialog(page: Page) {
	await page.goto('/projects/acme/warehouses/acme-wh');
	const panel = await openSettings(page, 'Protect or delete');
	await panel.getByRole('button', { name: 'Delete warehouse' }).click();
	const dialog = page.getByRole('dialog', { name: 'Delete warehouse acme-wh' });
	await expect(dialog).toBeVisible();
	return dialog;
}

/** The dialog with the warehouse's name typed. */
async function openNamed(page: Page) {
	const dialog = await openDialog(page);
	await dialog.getByLabel('Type acme-wh to confirm').fill('acme-wh');
	return dialog;
}

const plainDelete = (dialog: Locator) =>
	dialog.getByRole('button', { name: 'Delete warehouse', exact: true });

test('a delete waits for the warehouse’s name, and one that holds namespaces is refused with what a cascade would lose', async ({
	page,
}) => {
	await seed(page, {
		'DELETE /management/v1/warehouses/acme-wh': { status: 409, body: BOUND },
	});
	const dialog = await openDialog(page);
	await expect(dialog).toContainText('Its bucket acme-bucket and the files in it stay unless');
	await expect(dialog.getByRole('checkbox')).toHaveCount(1);

	const name = dialog.getByLabel('Type acme-wh to confirm');
	await expect(name).toBeFocused();
	await expect(plainDelete(dialog)).toBeDisabled();
	await page.keyboard.type('acme-w');
	await expect(plainDelete(dialog)).toBeDisabled();
	await page.keyboard.type('h');
	await plainDelete(dialog).click();

	await expect(dialog.getByTestId('delete-problem')).toHaveText(HELD);
	await expect(dialog.getByRole('checkbox', { name: CASCADE })).not.toBeChecked();
	await expect(dialog.getByTestId('hold-names').getByRole('listitem')).toHaveText([
		'acme-wh › bronze',
		'acme-wh › silver',
	]);
	// The consent names all that goes, not only what the refusal listed.
	await expect(dialog.getByTestId('delete-hold')).toContainText(
		'None of it can be restored afterwards, and neither can what was dropped in this warehouse before.',
	);

	expect(await deletePaths(page)).toEqual(['/management/v1/warehouses/acme-wh']);
});

for (const { bucketMissing, bucketInWords } of [
	{ bucketMissing: false, bucketInWords: 'Its bucket acme-bucket stays, with the files in it.' },
	{ bucketMissing: true, bucketInWords: 'Its bucket acme-bucket was gone already.' },
]) {
	test(`a cascade the person ticked is sent, and the toast reports what the catalog did: ${bucketInWords}`, async ({
		page,
	}) => {
		await seed(page, {
			'DELETE /management/v1/warehouses/acme-wh': { status: 409, body: BOUND },
			'DELETE /management/v1/warehouses/acme-wh?cascade=true': {
				...DELETED,
				namespaces_dropped: ['acme-wh$bronze', 'acme-wh$silver'],
				tables_removed: ['acme-wh$bronze$pages', 'acme-wh$bronze$scans', 'acme-wh$silver$features'],
				bucket_missing: bucketMissing,
			},
		});
		const dialog = await openNamed(page);
		await plainDelete(dialog).click();
		await dialog.getByRole('checkbox', { name: CASCADE }).click();
		await plainDelete(dialog).click();

		await expect(page.getByText('Deleted the warehouse acme-wh', { exact: true })).toBeVisible();
		await expect(
			page.getByText(`2 namespaces and 3 tables went with it. ${bucketInWords}`, { exact: true }),
		).toBeVisible();

		expect(await deletePaths(page)).toEqual([
			'/management/v1/warehouses/acme-wh',
			'/management/v1/warehouses/acme-wh?cascade=true',
		]);
	});
}

test('a warehouse whose dropped tables can still be restored is deleted only once the person gives them up', async ({
	page,
}) => {
	await seed(page, {
		'DELETE /management/v1/warehouses/acme-wh': { status: 409, body: IN_TRASH },
		'DELETE /management/v1/warehouses/acme-wh?cascade=true': { status: 409, body: FILES_WAIT },
	});
	const dialog = await openNamed(page);
	await plainDelete(dialog).click();

	await expect(dialog.getByTestId('delete-problem')).toHaveText(
		'Not deleted: what was dropped in this warehouse can still be restored.',
	);
	await expect(dialog.getByTestId('hold-names')).toHaveText('acme-wh › bronze › pages');
	await expect(dialog.getByTestId('delete-hold')).toContainText(
		'Once the warehouse is deleted, they can no longer be restored.',
	);
	await dialog.getByRole('checkbox', { name: 'Give up restoring these' }).click();
	await plainDelete(dialog).click();

	// The consent is refused for another reason, which it does not lift, so it is no longer offered.
	await expect(dialog.getByTestId('delete-problem')).toHaveText(
		'Not deleted: the files of 1 table that was dropped for good are still in the bucket, and maintenance has yet to delete them.',
	);
	await expect(dialog.getByTestId('hold-names')).toHaveText('acme-wh › bronze › scans');
	await expect(dialog.getByTestId('delete-hold')).toContainText(
		'Try again once maintenance has deleted them',
	);
	await expect(dialog.getByRole('checkbox', { name: CASCADE })).toHaveCount(0);
	expect(await deletePaths(page)).toEqual([
		'/management/v1/warehouses/acme-wh',
		'/management/v1/warehouses/acme-wh?cascade=true',
	]);
});

test('deleting the bucket too asks for its name as well, and only while it is ticked', async ({
	page,
}) => {
	await seed(page, {
		'DELETE /management/v1/warehouses/acme-wh?purge_bucket=true': {
			...DELETED,
			bucket_purged: true,
			objects_purged: 413,
		},
	});
	const dialog = await openNamed(page);
	const purge = dialog.getByRole('checkbox', { name: PURGE });
	const bucket = dialog.getByLabel('Type acme-bucket to confirm');
	const both = dialog.getByRole('button', { name: 'Delete warehouse and bucket' });

	await expect(purge).not.toBeChecked();
	await expect(bucket).toHaveCount(0);
	await purge.click();
	await expect(both).toBeDisabled();
	await bucket.fill('acme-bucke');
	await expect(both).toBeDisabled();

	await purge.click();
	await expect(bucket).toHaveCount(0);
	await expect(plainDelete(dialog)).toBeEnabled();

	await purge.click();
	await bucket.fill('acme-bucket');
	await both.click();
	await expect(
		page.getByText('Its bucket acme-bucket is deleted, with everything in it.', { exact: true }),
	).toBeVisible();

	expect(await deletePaths(page)).toEqual(['/management/v1/warehouses/acme-wh?purge_bucket=true']);
});

test('a delete that protection stops says what is protected and where to clear it, and offers no way past it', async ({
	page,
}) => {
	const door = 'DELETE /management/v1/warehouses/acme-wh';
	await seed(page, {
		[door]: { status: 409, body: BOUND },
		[`${door}?cascade=true`]: { status: 409, body: PROTECTED_INSIDE },
	});
	const dialog = await openNamed(page);
	await plainDelete(dialog).click();
	await dialog.getByRole('checkbox', { name: CASCADE }).click();
	await plainDelete(dialog).click();
	await expect(dialog.getByTestId('delete-problem')).toHaveText(
		'Not deleted: a table in it is protected.',
	);
	await expect(
		dialog.getByTestId('delete-protected').getByRole('link', { name: 'acme-wh › bronze › pages' }),
	).toHaveAttribute('href', '/projects/acme/tables/acme-wh%24bronze%24pages');
	await expect(dialog.getByRole('checkbox')).toHaveCount(2);

	// Somebody protected the warehouse itself since the page was read.
	await seed(page, {
		[`${door}?cascade=true`]: { status: 409, body: PROTECTED },
		[door]: { status: 409, body: PROTECTED },
		'GET /management/v1/warehouses/acme-wh': { ...WAREHOUSE, protected: true },
	});
	await plainDelete(dialog).click();
	await expect(dialog.getByTestId('delete-problem')).toHaveText(
		'Not deleted: the warehouse is protected.',
	);
	await dialog.getByRole('button', { name: 'Cancel' }).click();
	const panel = page.getByTestId('settings-panel');
	await expect(panel.getByRole('switch', { name: 'Protected' })).toBeChecked();
	await expect(panel.getByRole('button', { name: 'Delete warehouse' })).toBeDisabled();
});

for (const { what, answer, says } of [
	{ what: 'a confirmed delete', answer: DELETED },
	{
		what: 'a delete that nothing confirmed',
		answer: { status: 503, body: { detail: 'Service Unavailable' } },
		says: 'Not confirmed: the catalog failed (HTTP 503), so it may have been deleted. Reload to see.',
	},
]) {
	test(`${what} takes the warehouse out of the list and out of the tree without a reload`, async ({
		page,
	}) => {
		await seed(page, {
			'DELETE /management/v1/warehouses/acme-wh': answer,
			'GET /v1/namespace/%24/list': { namespaces: ['acme-wh', 'lance_catalog'] },
			'GET /v1/namespace/lance_catalog/list': { namespaces: ['ns'] },
		});
		const dialog = await openNamed(page);
		const inTree = page.getByRole('treeitem', { name: 'acme-wh', includeHidden: true });
		await expect(inTree).toHaveCount(1);
		if (says !== undefined) {
			await plainDelete(dialog).click();
			await expect(dialog.getByTestId('delete-problem')).toHaveText(says);
		}
		// Only the reads that the delete makes itself can remove the rows: this test reloads nothing and sends no event.
		await seed(page, {
			'GET /management/v1/warehouses': { warehouses: [] },
			'GET /management/v1/warehouses/acme-wh': {
				status: 404,
				body: { detail: 'warehouse not found: acme-wh' },
			},
			'GET /management/v1/projects/acme': { ...PROJECT, warehouses: [] },
			'GET /v1/namespace/%24/list': { namespaces: ['lance_catalog'] },
		});
		// A warehouse that is listed and has no record is the estate's own, which a deleted one must not pass for while
		// that list is still an old one.
		let release = (): void => {};
		const held = new Promise<void>((resolve) => (release = resolve));
		await page.route('**/api/catalog/v1/namespace/%24/list', async (route) => {
			await held;
			await route.continue();
		});

		await plainDelete(dialog).click();
		if (says !== undefined) {
			// It was done after all, which the page behind the question reads again.
			await expect(page.getByTestId('warehouse-not-visible')).toBeVisible();
		} else await expect(page).toHaveURL('/projects/acme/warehouses');
		release();
		await expect(page.getByRole('dialog')).toHaveCount(0);
		await expect(page.locator('tbody').getByText('acme-wh')).toHaveCount(0);
		await expect(inTree).toHaveCount(0);
		const pages = page.getByRole('navigation', { name: 'Pages' });
		await expect(pages.getByRole('link', { name: 'lance_catalog' })).toBeVisible();
		await expect(pages.getByRole('link', { name: 'acme-wh' })).toHaveCount(0);
	});
}

test('no choice survives a close: the next opening starts from the plain delete again', async ({
	page,
}) => {
	await seed(page, {
		'DELETE /management/v1/warehouses/acme-wh': { status: 409, body: BOUND },
	});
	const dialog = await openNamed(page);
	await plainDelete(dialog).click();
	await dialog.getByRole('checkbox', { name: CASCADE }).click();
	await dialog.getByRole('checkbox', { name: PURGE }).click();
	await dialog.getByLabel('Type acme-bucket to confirm').fill('acme-bucket');
	await expect(dialog.getByRole('button', { name: 'Delete warehouse and bucket' })).toBeEnabled();

	await dialog.getByRole('button', { name: 'Cancel' }).click();
	await expect(dialog).toHaveCount(0);

	const panel = page.getByTestId('settings-panel');
	await panel.getByRole('button', { name: 'Delete warehouse' }).click();
	await expect(dialog.getByTestId('delete-problem')).toHaveCount(0);
	await expect(dialog.getByRole('checkbox', { name: CASCADE })).toHaveCount(0);
	await expect(dialog.getByRole('checkbox', { name: PURGE })).not.toBeChecked();
	await expect(dialog.getByLabel('Type acme-wh to confirm')).toHaveValue('');
	await expect(plainDelete(dialog)).toBeDisabled();
	await dialog.getByRole('checkbox', { name: PURGE }).click();
	await expect(dialog.getByLabel('Type acme-bucket to confirm')).toHaveValue('');
});

test('Escape does not close the question while its delete is out, and the refusal is shown in it', async ({
	page,
}) => {
	let answer: () => Promise<void> = async () => {};
	const asked = new Promise<void>((resolve) => {
		void page.route('**/api/catalog/management/v1/warehouses/acme-wh*', async (route) => {
			if (route.request().method() !== 'DELETE') return route.fallback();
			answer = () =>
				route.fulfill({
					status: 409,
					contentType: 'application/problem+json',
					body: JSON.stringify(BOUND),
				});
			resolve();
		});
	});

	const dialog = await openNamed(page);
	await plainDelete(dialog).click();
	await asked;
	await page.keyboard.press('Escape');
	await answer();
	await expect(dialog.getByTestId('delete-problem')).toHaveText(HELD);
	await page.keyboard.press('Escape');
	await expect(dialog).toHaveCount(0);
});

test('a warehouse git declares says so in the list and on its page, which has no settings its doors refuse', async ({
	page,
}) => {
	// The catalog refuses these writes on a warehouse that git declares. The estate's own warehouse is in the root listing
	// but has no record, so the project's list must not show it.
	const declared = { ...WAREHOUSE, managed_by: 'git' };
	await seed(page, {
		'GET /management/v1/warehouses': { warehouses: [declared] },
		'GET /management/v1/warehouses/acme-wh': declared,
		'GET /v1/namespace/%24/list': { namespaces: ['acme-wh', 'lance_catalog'] },
		'GET /v1/namespace/lance_catalog/list': { namespaces: ['ns'] },
	});
	await page.goto('/projects/acme/warehouses');

	await expect(page.locator('tbody tr', { hasText: 'acme-wh' })).toContainText('Declared in git');
	await expect(page.locator('tbody tr', { hasText: 'lance_catalog' })).toHaveCount(0);
	await expect(
		page.getByRole('navigation', { name: 'Pages' }).getByRole('link', { name: 'lance_catalog' }),
	).toHaveAttribute('href', '/estate/warehouses/lance_catalog');

	await page.goto('/projects/acme/warehouses/acme-wh');
	await expect(page.locator('#main-content').getByText('Declared in git')).toBeVisible();
	await expect(page.getByText('s3://acme-bucket')).toBeVisible();
	await page.waitForLoadState('networkidle');
	await expect(page.getByRole('button', { name: 'Settings' })).toHaveCount(0);
});
