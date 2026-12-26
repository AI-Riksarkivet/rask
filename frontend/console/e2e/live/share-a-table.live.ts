import { expect, test, type Browser, type Page } from '@playwright/test';
import { tableFromArrays, tableToIPC } from 'apache-arrow';
import { expectPerson, giveAccess, peopleOn, takeBack } from '../access-page';

// Two people share a table, each in a browser of their own. They are the development Dex's, and they sign in there.

type Person = { page: Page; key: string; authorization: string };

/** Opens `path` as somebody who is not signed in yet: the issuer asks who they are and sends them back to it. */
async function signIn(browser: Browser, who: string, path: string): Promise<Person> {
	const page = await (await browser.newContext()).newPage();
	await page.goto(path);
	await page.locator('input[name="login"]').fill(`${who}@example.com`);
	await page.locator('input[name="password"]').fill('password');
	const me = page.waitForResponse('**/management/v1/me');
	await page.locator('button[type="submit"]').click();
	const answer = await me;
	const { sub } = (await answer.json()) as { sub: string };
	const authorization = (await answer.request().headerValue('authorization')) ?? '';
	return { page, key: sub, authorization };
}

/** Makes a project that nobody else holds anything in, and a table with two rows in it. */
async function makeTable({ page, authorization }: Person) {
	const project = `browser-${Date.now().toString(36)}`;
	const table = `${project}$harbour$boats`;
	const send = (path: string, body: BodyInit, type = 'application/json') =>
		// A grant that the step before wrote may not be readable yet.
		expect(async () => {
			// With `fetch`, because a failed `page.request` prints its headers, the token among them, in what CI keeps.
			const answer = await fetch(new URL(`/api/catalog${path}`, page.url()), {
				method: 'POST',
				headers: { authorization, 'content-type': type },
				body,
			});
			expect([200, 201, 409], `${path}: ${await answer.text()}`).toContain(answer.status);
		}).toPass({ timeout: 30_000 });
	await send('/management/v1/projects', JSON.stringify({ id: project }));
	await send('/management/v1/warehouses', JSON.stringify({ id: project, project }));
	await send(`/v1/namespace/${encodeURIComponent(`${project}$harbour`)}/create`, '{}');
	await send(
		`/v1/table/${encodeURIComponent(table)}/create`,
		Buffer.from(tableToIPC(tableFromArrays({ boat: ['Vega', 'Siri'] }), 'stream')),
		'application/vnd.apache.arrow.stream',
	);
	return { project, table };
}

test('somebody who is given a table reads it, and no longer once that is taken back', async ({
	browser,
}) => {
	const alice = await signIn(browser, 'alice', '/');
	const { project, table } = await makeTable(alice);
	const path = table.replaceAll('$', ' › ');
	const address = `/projects/${project}/tables/${encodeURIComponent(table)}`;

	const bob = await signIn(browser, 'bob', `${address}?tab=preview`);
	const hidden = bob.page.getByText(`No table ${path} that you can see`);
	await expect(hidden).toBeVisible();

	await alice.page.goto(`${address}?tab=access`);
	await giveAccess(alice.page, { who: bob.key, shown: 'bob', level: 'Reader' });
	const people = peopleOn(alice.page, 'table');
	await expectPerson(people, bob.key, {
		name: 'bob',
		can: ['See', 'Read'],
		through: 'Reader of this table',
	});
	const refused: string[] = [];
	bob.page.on('response', (answer) => {
		// The catalog answers 404 for some of what a reader may not see.
		if ([403, 404].includes(answer.status())) refused.push(new URL(answer.url()).pathname);
	});
	await bob.page.reload();
	await expect(bob.page.getByRole('cell', { name: 'Vega' })).toBeVisible();
	await bob.page.goto(address);
	await expect(bob.page.getByTestId('last-written')).toContainText('alice');
	await bob.page.goto(`/projects/${project}`);
	await expect(bob.page.getByRole('main')).toContainText(
		'You are not a member, so you see only what you were given access to.',
	);
	for (const [fact, readers] of [
		['project-maintenance-fact', 'admins'],
		['project-labels-fact', 'members'],
	] as const)
		await expect(bob.page.getByTestId(fact)).toHaveText(`Shown to the ${readers} of this project`);
	expect(refused, 'what their pages asked for and were refused').toEqual([]);

	await takeBack(alice.page, people, {
		who: bob.key,
		shown: 'bob',
		level: 'reader',
		on: `table ${path}`,
		says: 'They can no longer see or read this table.',
	});
	await expect(alice.page.getByTestId('access-outcome')).toHaveText(
		'bob is no longer a reader of this table.',
	);
	await bob.page.goto(address);
	await expect(hidden).toBeVisible();
});
