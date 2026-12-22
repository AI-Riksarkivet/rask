import { test, expect, type Page } from '@playwright/test';
import { mockMe, signIn, TOKEN } from './session';
import { MOCK_CATALOG } from './ports';

// Deleting a warehouse. The first delete carries no option. `cascade` and `force` are offered only after the refusal that
// asks for them, and `purge_bucket` only while the typed name is the bucket's. The success message must come from the
// answer, because the catalog can delete the warehouse and keep the bucket.
//
// Each seed names the full query, so a delete with other options gets the mock's 404.

const WAREHOUSE = {
	id: 'acme-wh',
	project: 'acme',
	bucket: 'acme-bucket',
	root_uri: 's3://acme-bucket',
	status: 'active',
	created_at: '2026-07-01T00:00:00Z',
};

/** The catalog's words when the warehouse still holds namespaces. */
const BOUND_DETAIL =
	"warehouse 'acme-wh' still holds 2 namespace(s): acme-wh$bronze, acme-wh$silver. " +
	'Drop them first, or pass ?cascade=true to drop exactly those with the warehouse.';

/** The catalog's words when the warehouse is protected, a 409 as well. */
const PROTECTED_DETAIL =
	"warehouse 'acme-wh' is protected against deletion. Pass force=true to override " +
	'(protection only — the same authorization is still required), or clear the flag first.';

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
/** What the dialog says of `BOUND`. */
const HELD = 'Not deleted: this warehouse is not empty.';
/** The consent to a cascade, for namespaces and for the trash. */
const CASCADE = /everything in them|Give up restoring/;
const PROTECTED = {
	type: 'https://lance.org/problems/protectedcontainererror',
	title: 'ProtectedContainerError',
	status: 409,
	code: 3,
	detail: PROTECTED_DETAIL,
};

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
	await seed(page, { 'GET /management/v1/warehouses': { warehouses: [WAREHOUSE] } });
});

async function openDialog(page: Page) {
	await page.goto('/projects/acme?tab=warehouses');
	await page.getByRole('button', { name: 'Delete warehouse acme-wh', exact: true }).click();
	const dialog = page.getByRole('dialog');
	await expect(dialog.getByText('Delete warehouse acme-wh')).toBeVisible();
	return dialog;
}

test('the plain delete goes first, and a warehouse that holds namespaces is refused with what a cascade would lose', async ({
	page,
}) => {
	await seed(page, {
		'DELETE /management/v1/warehouses/acme-wh': { status: 409, body: BOUND },
	});
	const dialog = await openDialog(page);

	await expect(dialog).toContainText('stay, and the name acme-wh and the bucket stay reserved');

	await expect(dialog.getByRole('checkbox', { name: CASCADE })).toHaveCount(0);
	await expect(dialog.getByRole('checkbox', { name: /force/i })).toHaveCount(0);

	await dialog.getByRole('button', { name: 'Delete warehouse' }).click();

	await expect(dialog.getByTestId('delete-problem')).toHaveText(HELD);
	const cascade = dialog.getByRole('checkbox', { name: CASCADE });
	await expect(cascade).toBeVisible();
	await expect(cascade).toHaveAttribute('aria-checked', 'false');
	await expect(dialog.getByTestId('hold-names').getByRole('listitem')).toHaveText([
		'acme-wh › bronze',
		'acme-wh › silver',
	]);
	// The consent names all that goes, not only what the refusal listed.
	await expect(dialog.getByTestId('delete-hold')).toContainText(
		'Every namespace and table inside them leaves the catalog too, with the access grants on them.',
	);
	await expect(dialog.getByTestId('delete-hold')).toContainText(
		'neither it nor anything dropped from this warehouse earlier can be restored. Without the purge the files stay',
	);

	expect(await deletePaths(page)).toEqual(['/management/v1/warehouses/acme-wh']);
});

for (const { bucketMissing, bucketInWords } of [
	{ bucketMissing: false, bucketInWords: 'bucket acme-bucket kept' },
	{ bucketMissing: true, bucketInWords: 'bucket acme-bucket no longer existed' },
]) {
	test(`a cascade the person ticked is sent, and the toast reports what the catalog did: ${bucketInWords}`, async ({
		page,
	}) => {
		await seed(page, {
			'DELETE /management/v1/warehouses/acme-wh': { status: 409, body: BOUND },
			'DELETE /management/v1/warehouses/acme-wh?cascade=true': {
				id: 'acme-wh',
				bucket: 'acme-bucket',
				namespaces_dropped: ['acme-wh$bronze', 'acme-wh$silver'],
				tables_removed: ['acme-wh$bronze$pages', 'acme-wh$bronze$scans', 'acme-wh$silver$features'],
				tuples_revoked: 7,
				bucket_missing: bucketMissing,
				bucket_purged: false,
				objects_purged: 0,
			},
		});
		const dialog = await openDialog(page);
		await dialog.getByRole('button', { name: 'Delete warehouse' }).click();
		await expect(dialog.getByTestId('delete-problem')).toHaveText(HELD);

		await dialog.getByRole('checkbox', { name: CASCADE }).click();
		await dialog.getByRole('button', { name: 'Delete warehouse' }).click();

		// All from the answer, which says whether the bucket was kept or was not there.
		await expect(
			page.getByText(
				`Deleted warehouse acme-wh: dropped 2 namespaces (acme-wh$bronze, acme-wh$silver); removed 3 tables; revoked 7 grants; ${bucketInWords}.`,
			),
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
	const dialog = await openDialog(page);
	await dialog.getByRole('button', { name: 'Delete warehouse' }).click();

	await expect(dialog.getByTestId('delete-problem')).toHaveText(
		'Not deleted: this warehouse’s trash holds dropped objects that can still be restored.',
	);
	await expect(dialog.getByTestId('hold-names')).toHaveText('acme-wh › bronze › pages');
	await expect(dialog.getByTestId('delete-hold')).toContainText(
		'they can no longer be restored. Without the purge their files stay',
	);
	await dialog.getByRole('checkbox', { name: 'Give up restoring these' }).click();
	await dialog.getByRole('button', { name: 'Delete warehouse' }).click();

	// The consent is refused for another reason, which it does not lift, so it is no longer offered.
	await expect(dialog.getByTestId('delete-problem')).toHaveText(
		'Not deleted: the files of 1 destroyed table are still in the bucket, waiting for maintenance to delete them.',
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

test('the purge stays inert until the bucket name is typed, and disarms when it stops matching', async ({
	page,
}) => {
	await seed(page, {
		'DELETE /management/v1/warehouses/acme-wh?purge_bucket=true': {
			id: 'acme-wh',
			bucket: 'acme-bucket',
			namespaces_dropped: [],
			tables_removed: [],
			tuples_revoked: 3,
			bucket_missing: false,
			bucket_purged: true,
			objects_purged: 413,
		},
	});
	const dialog = await openDialog(page);

	const purge = dialog.getByRole('checkbox', { name: /purge/i });
	const confirm = dialog.getByLabel('Type the bucket name to confirm the purge');
	const submit = dialog.getByRole('button', { name: /^Delete/ });

	await expect(purge).toBeDisabled();
	await confirm.fill('acme');
	await expect(purge).toBeDisabled();
	await confirm.fill('acme-bucket');
	await expect(purge).toBeEnabled();

	await purge.click();
	await expect(submit).toHaveText('Delete and purge bucket');

	await confirm.fill('acme-bucke');
	await expect(submit).toHaveText('Delete warehouse');
	await confirm.fill('acme-bucket');
	await expect(submit).toHaveText('Delete and purge bucket');

	await submit.click();
	await expect(
		page.getByText(
			'Deleted warehouse acme-wh: no namespaces dropped; no tables removed; revoked 3 grants; purged bucket acme-bucket and the 413 object versions in it.',
		),
	).toBeVisible();

	expect(await deletePaths(page)).toEqual(['/management/v1/warehouses/acme-wh?purge_bucket=true']);
});

test('force is offered only after a protection refusal, and says what it does NOT override', async ({
	page,
}) => {
	await seed(page, {
		'DELETE /management/v1/warehouses/acme-wh': { status: 409, body: PROTECTED },
		'DELETE /management/v1/warehouses/acme-wh?force=true': {
			id: 'acme-wh',
			bucket: 'acme-bucket',
			namespaces_dropped: [],
			tables_removed: [],
			tuples_revoked: 1,
			bucket_missing: false,
			bucket_purged: false,
			objects_purged: 0,
		},
	});
	const dialog = await openDialog(page);
	await expect(dialog.getByRole('checkbox', { name: /force/i })).toHaveCount(0);

	await dialog.getByRole('button', { name: 'Delete warehouse' }).click();
	await expect(dialog.getByTestId('delete-problem')).toHaveText(PROTECTED_DETAIL);

	const force = dialog.getByRole('checkbox', { name: /force/i });
	await expect(force).toBeVisible();
	await expect(dialog).toContainText('It is not an authorization override');
	// This refusal names no namespaces.
	await expect(dialog.getByRole('checkbox', { name: CASCADE })).toHaveCount(0);

	await force.click();
	await dialog.getByRole('button', { name: 'Delete warehouse' }).click();
	await expect(
		page.getByText(
			'Deleted warehouse acme-wh: no namespaces dropped; no tables removed; revoked 1 grant; bucket acme-bucket kept.',
		),
	).toBeVisible();

	expect(await deletePaths(page)).toEqual([
		'/management/v1/warehouses/acme-wh',
		'/management/v1/warehouses/acme-wh?force=true',
	]);
});

test('a DISARMED purge sends no purge_bucket, and the toast still reports the bucket as kept', async ({
	page,
}) => {
	// Only the delete without options is seeded.
	await seed(page, {
		'DELETE /management/v1/warehouses/acme-wh': {
			id: 'acme-wh',
			bucket: 'acme-bucket',
			namespaces_dropped: [],
			tables_removed: [],
			tuples_revoked: 2,
			bucket_missing: false,
			bucket_purged: false,
			objects_purged: 0,
		},
	});
	const dialog = await openDialog(page);
	const confirm = dialog.getByLabel('Type the bucket name to confirm the purge');

	// The box stays checked when the typed name is changed afterwards.
	await confirm.fill('acme-bucket');
	await dialog.getByRole('checkbox', { name: /purge/i }).click();
	await expect(dialog.getByRole('checkbox', { name: /purge/i })).toHaveAttribute(
		'aria-checked',
		'true',
	);
	await confirm.fill('acme-bucke');

	await dialog.getByRole('button', { name: /^Delete/ }).click();

	// Wait for the message before reading the mock's list: right after the click the request may not have arrived.
	await expect(
		page.getByText(
			'Deleted warehouse acme-wh: no namespaces dropped; no tables removed; revoked 2 grants; bucket acme-bucket kept.',
		),
	).toBeVisible();
	expect(await deletePaths(page)).toEqual(['/management/v1/warehouses/acme-wh']);
});

test('a confirmed delete re-reads the registry: the row is gone without a reload', async ({
	page,
}) => {
	await seed(page, {
		'DELETE /management/v1/warehouses/acme-wh': {
			id: 'acme-wh',
			bucket: 'acme-bucket',
			namespaces_dropped: [],
			tables_removed: [],
			tuples_revoked: 2,
			bucket_missing: false,
			bucket_purged: false,
			objects_purged: 0,
		},
	});
	const dialog = await openDialog(page);
	// Only the read that `deleteWarehouse` makes itself can remove the row: this test reloads nothing and sends no event.
	await seed(page, { 'GET /management/v1/warehouses': { warehouses: [] } });

	await dialog.getByRole('button', { name: 'Delete warehouse' }).click();
	await expect(page.getByText('Deleted warehouse acme-wh:')).toBeVisible();
	await expect(page.getByRole('dialog')).toHaveCount(0);
	await expect(
		page.getByRole('button', { name: 'Delete warehouse acme-wh', exact: true }),
	).toHaveCount(0);
});

test('no opt-in survives a close: the next open starts from the plain delete again', async ({
	page,
}) => {
	await seed(page, {
		'DELETE /management/v1/warehouses/acme-wh': { status: 409, body: BOUND },
	});
	const dialog = await openDialog(page);
	await dialog.getByRole('button', { name: 'Delete warehouse' }).click();
	await dialog.getByRole('checkbox', { name: CASCADE }).click();
	await dialog.getByLabel('Type the bucket name to confirm the purge').fill('acme-bucket');
	await dialog.getByRole('checkbox', { name: /purge/i }).click();
	await expect(dialog.getByRole('button', { name: /^Delete/ })).toHaveText(
		'Delete and purge bucket',
	);

	await dialog.getByRole('button', { name: 'Cancel' }).click();
	await expect(page.getByRole('dialog')).toHaveCount(0);

	const reopened = await openDialog(page);
	// Nothing chosen in the first opening may carry over.
	await expect(reopened.getByTestId('delete-problem')).toHaveCount(0);
	await expect(reopened.getByRole('checkbox', { name: CASCADE })).toHaveCount(0);
	await expect(reopened.getByLabel('Type the bucket name to confirm the purge')).toHaveValue('');
	await expect(reopened.getByRole('checkbox', { name: /purge/i })).toBeDisabled();
	await expect(reopened.getByRole('button', { name: /^Delete/ })).toHaveText('Delete warehouse');
});

test('a refusal that lands after its opening closed reaches no later opening', async ({ page }) => {
	// The first warehouse's delete is answered after its dialog was closed. Shown in the second warehouse's dialog, its
	// refusal would offer a cascade there.
	await seed(page, {
		'GET /management/v1/warehouses': {
			warehouses: [WAREHOUSE, { ...WAREHOUSE, id: 'beta-wh', bucket: 'beta-bucket' }],
		},
		'DELETE /management/v1/warehouses/beta-wh': {
			id: 'beta-wh',
			bucket: 'beta-bucket',
			namespaces_dropped: [],
			tables_removed: [],
			tuples_revoked: 0,
			bucket_missing: false,
			bucket_purged: false,
			objects_purged: 0,
		},
	});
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

	const dialog = await openDialog(page);
	await dialog.getByRole('button', { name: 'Delete warehouse' }).click();
	await asked;
	await page.keyboard.press('Escape');
	await expect(page.getByRole('dialog')).toHaveCount(0);
	await answer();

	await page.getByRole('button', { name: 'Delete warehouse beta-wh', exact: true }).click();
	const second = page.getByRole('dialog');
	await expect(second.getByText('Delete warehouse beta-wh')).toBeVisible();
	await expect(second.getByTestId('delete-problem')).toHaveCount(0);
	await expect(second.getByRole('checkbox', { name: CASCADE })).toHaveCount(0);
	await second.getByRole('button', { name: 'Delete warehouse' }).click();
	await expect(page.getByText('Deleted warehouse beta-wh:')).toBeVisible();
	expect(await deletePaths(page)).toEqual(['/management/v1/warehouses/beta-wh']);
});

test('a warehouse git declares says so, and offers no lifecycle control its doors refuse', async ({
	page,
}) => {
	// The catalog refuses these writes on a warehouse that git declares. The estate's own warehouse is in the root listing
	// but has no record, so the project's list must not show it.
	await seed(page, {
		'GET /management/v1/warehouses': { warehouses: [{ ...WAREHOUSE, managed_by: 'git' }] },
		'GET /v1/namespace/%24/list': { namespaces: ['acme-wh', 'lance_catalog'] },
	});
	await page.goto('/projects/acme?tab=warehouses');

	const marker = page.locator('#git-acme-wh');
	await expect(marker).toContainText('Declared in git');
	for (const name of ['Delete warehouse acme-wh', 'deactivate']) {
		const control = page.getByRole('button', { name, exact: true });
		await expect(control).toBeDisabled();
		await expect(control).toHaveAttribute('aria-describedby', 'git-acme-wh');
	}

	await expect(page.locator('tbody tr', { hasText: 'lance_catalog' })).toHaveCount(0);
	await expect(
		page.getByRole('navigation', { name: 'Pages' }).getByRole('link', { name: 'lance_catalog' }),
	).toHaveAttribute('href', '/estate/warehouses/lance_catalog');
	expect(await deletePaths(page)).toEqual([]);
});
