// What a reader may do, as both mock catalogs answer it: an admin's bearer everything but what a test denied it, any other
// bearer nothing.

import { TOKEN } from './session';

/** What the reader may do on many objects, in one request. */
export const SELF_VIEW_PATH = '/management/v1/access/my-permissions';

/** `denied` names an action on every object, `can_drop`, or on one, `table acme$raw$orders can_drop`. An object asked about
 *  with its uuid is denied by that, never by its name. */
export function mayDo(
	bearer: string,
	denied: ReadonlySet<string>,
	{ kind, id, uuid, relation }: { kind: string; id: string; uuid?: string; relation: string },
): boolean {
	return (
		bearer.startsWith(TOKEN.admin) &&
		!denied.has(relation) &&
		!denied.has(`${kind} ${uuid ?? id} ${relation}`)
	);
}

type Item = { kind: string; id: string; uuid?: string; relations?: string[] };

export function selfViewDoor(
	body: unknown,
	bearer: string,
	denied: ReadonlySet<string> = new Set(),
): Response {
	const items = (body as { items?: Item[] } | null)?.items ?? [];
	// The catalog too refuses more than 1000 pairs, and counts whether the reader may see the object as one.
	const pairs = items.reduce((n, item) => n + (item.relations?.length ?? 0) + 1, 0);
	if (pairs > 1000) return Response.json({ detail: 'more than 1000 checks' }, { status: 400 });
	return Response.json({
		results: items.map(({ kind, id, uuid, relations = [] }) => ({
			kind,
			id,
			uuid: uuid ?? null,
			permissions: Object.fromEntries(
				relations.map((relation) => [
					relation,
					mayDo(bearer, denied, { kind, id, uuid, relation }),
				]),
			),
		})),
	});
}
