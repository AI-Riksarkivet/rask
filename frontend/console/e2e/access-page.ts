import { expect, type Locator, type Page } from '@playwright/test';
import { pasteSubject } from './principal-field';

// The Access page of a project, a warehouse, a namespace or a table (`#lib/access/ObjectAccess.svelte`).

const ABILITIES = ['See', 'Read', 'Write', 'Manage', 'Maintain', 'Give access'] as const;
type Ability = (typeof ABILITIES)[number];

/** The list of people, one row for each. */
export const peopleOn = (page: Page, kind: string): Locator =>
	page.getByRole('table', { name: `Who can do what on this ${kind}` });

/** Checks what a person's row says: their name, exactly what they can do, and through what. */
export async function expectPerson(
	people: Locator,
	key: string,
	{ name = key, can, through }: { name?: string; can: readonly Ability[]; through: string },
): Promise<void> {
	await expect(people.locator(`tr[data-key="${key}"]`).getByRole('cell')).toHaveText([
		name,
		...ABILITIES.map((ability) => (can.includes(ability) ? 'yes' : '–no')),
		through,
		'',
	]);
}

type Edge = { source: string; target: string; relation: string };

/** What an object's `access/graph` answers: the grants on it. */
export const accessGraph = (object: string, edges: Edge[]) => ({
	object,
	nodes: [...new Set([object, ...edges.map((edge) => edge.source)])].map((id) => ({
		id,
		type: id.split(':')[0],
		label: id,
	})),
	edges,
});

/** Takes a level back on the person's row, and checks what the question says first. */
export async function takeBack(
	page: Page,
	people: Locator,
	{
		who,
		shown = who,
		level,
		on,
		says,
	}: { who: string; shown?: string; level: string; on: string; says: string },
): Promise<void> {
	await people.locator(`tr[data-key="${who}"]`).click();
	await page
		.getByTestId('access-why')
		.getByRole('button', { name: `Take back ${level}` })
		.click();
	const question = page.getByRole('alertdialog', {
		name: `Take back ${level} on ${on} from ${shown}?`,
	});
	await expect(question).toContainText(says);
	await question.getByRole('button', { name: 'Take back' }).click();
}

/** Gives someone a level through the dialog. `level` starts its label, and `rare` is a level shown only on request.
 *  `shown` is what the field calls them, where that is not their key. */
export async function giveAccess(
	page: Page,
	{
		who,
		shown,
		level,
		rare = false,
	}: { who: string; shown?: string; level: string; rare?: boolean },
): Promise<void> {
	await page.getByRole('button', { name: 'Give access', exact: true }).click();
	const dialog = page.getByRole('dialog', { name: /^Give access to / });
	await pasteSubject(page, dialog, 'Person or role', who, shown);
	if (rare) await dialog.getByRole('button', { name: /more levels?$/ }).click();
	await dialog.getByRole('radio', { name: new RegExp(`^${level}`) }).check();
	await dialog.getByRole('button', { name: 'Give access' }).click();
}
