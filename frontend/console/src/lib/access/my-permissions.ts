/**
 * Plans the calls to `POST /management/v1/access/my-permissions`, which answers what the caller may do to
 * many objects. The door refuses a call past either limit below with 400.
 */
import type { components } from '#lib/api/generated/catalog.ts';

export type SelfViewKind = components['schemas']['SelfViewKind'];

/** One object and the actions asked of it. */
export type PermissionItem = {
	kind: SelfViewKind;
	id: string;
	/** Names a dropped table or namespace, whose name another object may have by now. */
	uuid?: string;
	relations: readonly string[];
};

/** The most (relation, object) pairs one call may ask. */
export const PAIRS_PER_CALL = 1000;
/** The most names one call may resolve. */
export const NAMES_PER_CALL = 100;

/** The kinds named by name, which the door resolves. */
const BY_NAME: ReadonlySet<SelfViewKind> = new Set(['table', 'namespace']);

/** An item's pairs. The door adds one for the object's visibility when the item does not ask it, so one is
 *  always counted. */
const pairsOf = (item: PermissionItem): number => item.relations.length + 1;

/** `items` split into as few calls as the door takes, in order. An item too large for one call is sent
 *  alone with its relations cut to fit. */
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
