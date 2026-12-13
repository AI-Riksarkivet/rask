/**
 * The caller's own verdicts on many objects at once, as the catalog's batch self-view answers them
 * (`POST /management/v1/access/my-permissions`): what a list page asks once for every row it shows and
 * every write each row offers. This module plans the calls; the page-wide cache that renders from it is
 * `#lib/remote/my-permissions.svelte.ts`.
 *
 * The door takes at most {@link PAIRS_PER_CALL} (relation, object) pairs a call, each object's
 * visibility counted among them where its item does not ask it, and resolves at most
 * {@link NAMES_PER_CALL} tables and namespaces by name; more is refused 400. A plan therefore counts
 * every item as its relations and one more, and starts a new call before either limit is passed.
 */
import type { components } from '#lib/api/generated/catalog.ts';

/** The kinds the batch self-view answers. */
export type SelfViewKind = components['schemas']['SelfViewKind'];

/** One object and the actions asked of it. */
export type PermissionItem = { kind: SelfViewKind; id: string; relations: readonly string[] };

/** The most (relation, object) pairs one call may ask. */
export const PAIRS_PER_CALL = 1000;
/** The most names (a table or a namespace) one call may resolve. */
export const NAMES_PER_CALL = 100;

/** The kinds a call names by name, which the door resolves. */
const BY_NAME: ReadonlySet<SelfViewKind> = new Set(['table', 'namespace']);

/** The pairs an item costs: its relations, and its object's visibility, counted whether or not it is
 *  among them, so a plan never passes the ceiling. */
const pairsOf = (item: PermissionItem): number => item.relations.length + 1;

/**
 * `items` split into the fewest calls the door takes, in the order given: one call for a page of rows,
 * more only when a page asks past a limit. An item asking more than a call may carry is sent alone
 * with its relations cut to fit, which no page of this console asks.
 */
export function planCalls(items: readonly PermissionItem[]): PermissionItem[][] {
	const calls: PermissionItem[][] = [];
	let call: PermissionItem[] = [];
	let pairs = 0;
	let names = 0;
	for (const asked of items) {
		const item =
			pairsOf(asked) > PAIRS_PER_CALL
				? { ...asked, relations: asked.relations.slice(0, PAIRS_PER_CALL - 1) }
				: asked;
		const named = BY_NAME.has(item.kind) ? 1 : 0;
		if (
			call.length > 0 &&
			(pairs + pairsOf(item) > PAIRS_PER_CALL || names + named > NAMES_PER_CALL)
		) {
			calls.push(call);
			call = [];
			pairs = 0;
			names = 0;
		}
		call.push(item);
		pairs += pairsOf(item);
		names += named;
	}
	if (call.length > 0) calls.push(call);
	return calls;
}
