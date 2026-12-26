// What a reader may do, as both mock catalogs answer it: an admin's bearer everything but what a test took from it, any
// other bearer nothing.

import { TOKEN } from './session';

/** What the reader may do on many objects, in one request. */
export const SELF_VIEW_PATH = '/management/v1/access/my-permissions';

/** What a test takes from an admin's bearer. An object that is asked about with its uuid is named by that, never by its
 *  name. */
export type Taken = {
	/** An action on every object, `can_drop`, or on one, `table acme$raw$orders can_drop`. */
	deny?: string[];
	/** All that is left on an object: `{ 'namespace acme$raw': ['can_get_metadata'] }`. */
	only?: Record<string, string[]>;
};

type Item = { kind: string; id: string; uuid?: string; relations?: string[] };

/** The actions answered when a request names none: those that an Access page reads. */
const EVERY_ACTION = [
	'can_get_metadata',
	'can_review_access',
	'can_read_assignments',
	'can_revoke_grant',
	...[
		'owner',
		'modifier',
		'writer',
		'reader',
		'describer',
		'creator',
		'registrar',
		'maintainer',
		'classifier',
		'tagger',
		'security_admin',
		'role_creator',
		'decider',
		'manage_grants',
		'pass_grants',
	].map((rung) => `can_grant_${rung}`),
];

export function selfViewDoor(
	body: unknown,
	bearer: string,
	{ deny = [], only = {} }: Taken = {},
): Response {
	const items = (body as { items?: Item[] } | null)?.items ?? [];
	// The catalog too refuses more than 1000 pairs, and counts whether the reader may see the object as one.
	const pairs = items.reduce((n, item) => n + (item.relations ?? EVERY_ACTION).length + 1, 0);
	if (pairs > 1000) return Response.json({ detail: 'more than 1000 checks' }, { status: 400 });
	return Response.json({
		results: items.map(({ kind, id, uuid, relations = EVERY_ACTION }) => {
			const object = `${kind} ${uuid ?? id}`;
			const may = (action: string): boolean =>
				bearer.startsWith(TOKEN.admin) &&
				!deny.includes(action) &&
				!deny.includes(`${object} ${action}`) &&
				(only[object]?.includes(action) ?? true);
			return {
				kind,
				id,
				uuid: uuid ?? null,
				permissions: Object.fromEntries(relations.map((action) => [action, may(action)])),
			};
		}),
	});
}
