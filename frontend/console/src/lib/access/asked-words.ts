/** How the authorization model's actions and levels read in a question, in its answer and in the list to pick from. */
import type { PickGroup, PickRow } from '#lib/PickField.svelte';
import { levelName, type Place } from './levels.ts';
import { definedRelations, grantableLevels } from './model-graph.ts';
import type { Question } from './question.ts';
import { aRung, rungNoun } from './rungs.ts';

/** What an action does to its object, where its own name does not read as that. */
const SAID: Readonly<Record<string, string>> = {
	can_get_metadata: 'see',
	can_read_data: 'read',
	can_write_data: 'write to',
	can_be_notified: 'be told about',
	can_create_table: 'make tables in',
	can_create_namespace: 'make namespaces in',
	can_create_materialized_view: 'make views in',
	can_create_warehouse: 'make warehouses in',
	can_create_role: 'make roles in',
	can_create_project: 'make projects in',
	can_register_table: 'register tables in',
	can_read_assignments: 'see who has access to',
	can_review_access: 'review the access to',
	can_revoke_grant: 'take back access to',
	can_skip_recovery_window: 'drop for good what is in',
	can_decide_access: 'ask what others may do on',
	can_set_contract: 'set the data contract of',
	can_set_protection: 'protect',
	can_list_roles: 'see the roles of',
};

/** `read`, `make tables in`, `give reader on`, or `null` for a relation that is no action. */
function actionWords(relation: string): string | null {
	if (!relation.startsWith('can_')) return null;
	const said = SAID[relation];
	if (said !== undefined) return said;
	const name = relation.slice('can_'.length);
	if (name.startsWith('grant_')) return `give ${rungNoun(name.slice('grant_'.length))} on`;
	const words = name.replaceAll('_', ' ');
	return words.includes(' ') ? `${words} on` : words;
}

/** A relation that only other relations of the model read. */
const isHelper = (relation: string): boolean =>
	/_effective$|_inheritance$|_below$|_above$/.test(relation);

/** What holds of someone and what they were asked about: `can read`, `cannot read`, `is an owner of`. */
export function claimWords(relation: string, holds: boolean): string {
	const action = actionWords(relation);
	if (action !== null) return `${holds ? 'can' : 'cannot'} ${action}`;
	if (isHelper(relation)) return `${holds ? 'holds' : 'does not hold'} ${relation} on`;
	return `${holds ? 'is' : 'is not'} ${aRung(relation)} of`;
}

/** The same of several people: `can read`, `are owners of`. */
export function claimsWords(relation: string): string {
	const action = actionWords(relation);
	if (action !== null) return `can ${action}`;
	return isHelper(relation) ? `hold ${relation} on` : `are ${rungNoun(relation)}s of`;
}

/** `materialized_view` reads `materialized view`. */
export const kindWords = (kind: string): string => kind.replaceAll('_', ' ');

/** An object as a question names it, `table:acme$bronze$pages`, in words. */
export function objectWords(object: string): string {
	const colon = object.indexOf(':');
	const place: Place = { kind: object.slice(0, colon), id: object.slice(colon + 1) };
	return colon < 0 ? object : `${kindWords(place.kind)} ${levelName(place)}`;
}

/** The question as it is asked, about someone called `who`. */
export function questionWords(question: Question, who: string): string {
	const { relation } = question;
	const action = actionWords(relation);
	switch (question.ask) {
		case 'why':
			return action === null
				? `Is ${who} ${aRung(relation)} of ${objectWords(question.object)}?`
				: `Can ${who} ${action} ${objectWords(question.object)}?`;
		case 'who':
			return action === null
				? `Who is ${aRung(relation)} of ${objectWords(question.object)}?`
				: `Who can ${action} ${objectWords(question.object)}?`;
		case 'what':
			return action === null
				? `Of which ${kindWords(question.type)}s is ${who} ${aRung(relation)}?`
				: `Which ${kindWords(question.type)}s can ${who} ${action}?`;
	}
}

/** An action or a level as the field to pick one shows it: `read it`, `be an owner of it`. */
export function askedWords(relation: string): string {
	const action = actionWords(relation);
	if (action !== null) return `${action} it`;
	return isHelper(relation) || relation === '' ? relation : `be ${aRung(relation)} of it`;
}

/** What is asked about most, in this order where the model defines it on the kind. */
const OFTEN = [
	'can_get_metadata',
	'can_read_data',
	'can_write_data',
	'can_create_table',
	'can_create_namespace',
	'can_create_warehouse',
	'can_administer',
	'can_drop',
	'can_delete',
	'can_maintain',
];

/** What can be asked about an object of a kind, narrowed to what `typed` finds. */
export function askable(dsl: string, kind: string, typed: string): PickGroup[] {
	const text = typed.trim().toLowerCase();
	const row = (relation: string): PickRow => ({
		value: relation,
		label: askedWords(relation),
		code: relation,
	});
	const found = ({ value, label }: PickRow): boolean =>
		`${value} ${label}`.toLowerCase().includes(text);
	const defined = definedRelations(dsl, kind);
	const often = OFTEN.filter((relation) => defined.includes(relation));
	const actions = defined.filter((r) => r.startsWith('can_') && !often.includes(r));
	const levels = grantableLevels(dsl, kind).map((level) => level.name);
	return [
		{ heading: 'Often asked', rows: often.map(row).filter(found) },
		{ heading: 'Every other action', rows: actions.map(row).filter(found) },
		{ heading: 'Levels', rows: levels.map(row).filter(found) },
	];
}
