/**
 * What the signed-in person may do on the objects a page shows: `gatesFor` for one object, `judge` and `gateOf` for the
 * rows of a list. Show a write control only when its gate is `allowed`. Each question is asked once and its answer kept
 * until the page is loaded again, so a grant made meanwhile does not show. An answer tells the reader's rights and not
 * the object's state: the catalog can still refuse the write, as it does in a deactivated warehouse.
 */
import * as v from 'valibot';
import { SvelteMap } from 'svelte/reactivity';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { planCalls, type PermissionItem } from '#lib/access/my-permissions.ts';
import { refusalReason } from '#lib/access/levels.ts';

type Wire = components['schemas'];

const KINDS = ['table', 'namespace', 'warehouse', 'project', 'classification'] as const;

const BatchSchema = mirrors<Wire['MyPermissionsBatchResponse']>()(
	v.object({
		results: v.array(
			v.object({
				kind: v.picklist(KINDS),
				id: v.string(),
				uuid: v.nullish(v.string()),
				permissions: v.record(v.string(), v.boolean()),
			}),
		),
	}),
);

/** Whether the reader may make a write. `unanswered` means that the call failed. */
export type Gate =
	| { state: 'pending' }
	| { state: 'allowed' }
	| { state: 'refused' }
	| { state: 'unanswered'; reason: string };

/** `uuid` names a dropped object, whose name another one may have by now. */
type Named = Pick<PermissionItem, 'kind' | 'id' | 'uuid'>;

const objectKey = ({ kind, id, uuid }: Named): string => [kind, id, uuid ?? ''].join('\u0000');
const pairKey = (object: Named, relation: string): string =>
	`${objectKey(object)}\u0000${relation}`;

const verdicts = new SvelteMap<string, Gate>();
const asked = new Set<string>();

async function send(items: PermissionItem[]): Promise<void> {
	const result = parsed(
		await catalogJSON('/management/v1/access/my-permissions', {
			method: 'POST',
			body: JSON.stringify({
				items: items.map(({ kind, id, uuid, relations }) => ({ kind, id, uuid, relations })),
			}),
		}),
		BatchSchema,
	);
	if (!result.ok) {
		const reason = refusalReason(result.status, result.detail);
		for (const item of items)
			for (const relation of item.relations)
				verdicts.set(pairKey(item, relation), { state: 'unanswered', reason });
		return;
	}
	const answers = new Map(
		result.data.results.map((r) => [
			objectKey({ kind: r.kind, id: r.id, uuid: r.uuid ?? undefined }),
			r.permissions,
		]),
	);
	for (const item of items) {
		const permissions = answers.get(objectKey(item));
		for (const relation of item.relations) {
			const allowed = permissions?.[relation];
			verdicts.set(
				pairKey(item, relation),
				allowed === undefined
					? { state: 'unanswered', reason: 'the catalog did not answer this action' }
					: { state: allowed ? 'allowed' : 'refused' },
			);
		}
	}
}

/** Asks for what was not asked yet. Call it from an effect over the rows on screen. */
export function judge(items: readonly PermissionItem[]): void {
	const fresh: PermissionItem[] = [];
	for (const item of items) {
		const unasked = item.relations.filter((r) => !asked.has(pairKey(item, r)));
		if (unasked.length === 0) continue;
		for (const r of unasked) asked.add(pairKey(item, r));
		fresh.push({ ...item, relations: unasked });
	}
	for (const call of planCalls(fresh)) {
		void send(call).catch((err: unknown) => {
			const reason = err instanceof Error ? err.message : String(err);
			for (const item of call)
				for (const relation of item.relations)
					verdicts.set(pairKey(item, relation), { state: 'unanswered', reason });
		});
	}
}

export function gateOf(object: Named, relation: string): Gate {
	return verdicts.get(pairKey(object, relation)) ?? { state: 'pending' };
}

/** The reader's gates on one object, asked for by an effect, so call it while a component is set up. `object` answers null
 *  while there is nothing to ask. */
export function gatesFor<const R extends string>(
	object: () => Named | null,
	relations: readonly R[],
) {
	$effect(() => {
		const named = object();
		if (named !== null) judge([{ ...named, relations }]);
	});
	const of = (relation: R): Gate => {
		const named = object();
		return named === null ? { state: 'pending' } : gateOf(named, relation);
	};
	return {
		of,
		may: (relation: R): boolean => of(relation).state === 'allowed',
		get all(): Gate[] {
			return relations.map(of);
		},
	};
}
