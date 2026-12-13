/**
 * The caller's own verdicts, for the page's life: a page asks for the (relation, object) pairs its
 * visible rows offer writes for (`judge`), the pairs not yet asked go to the catalog's batch self-view
 * in as few calls as it takes (`planCalls`: one for a page of rows), and every answer is held here, so
 * a page that comes back to a row asks nothing again. A write control renders only on a verdict that
 * allows it (`verdictOf`): a pair still out, or one whose call failed, offers none, and the failure is
 * said where the control would be.
 */
import * as v from 'valibot';
import { SvelteMap } from 'svelte/reactivity';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { planCalls, type PermissionItem, type SelfViewKind } from '#lib/access/my-permissions.ts';
import { refusalReason } from '#lib/access/levels.ts';

type Wire = components['schemas'];

const KINDS = ['table', 'namespace', 'warehouse', 'project', 'classification'] as const;

const BatchSchema = mirrors<Wire['MyPermissionsBatchResponse']>()(
	v.object({
		results: v.array(
			v.object({
				kind: v.picklist(KINDS),
				id: v.string(),
				permissions: v.record(v.string(), v.boolean()),
			}),
		),
	}),
);

/** What the caller may do about one (relation, object) pair. */
export type Verdict =
	| { state: 'pending' }
	| { state: 'answered'; allowed: boolean }
	| { state: 'unanswered'; reason: string };

const objectKey = (kind: SelfViewKind, id: string): string => `${kind}\u0000${id}`;
const pairKey = (kind: SelfViewKind, id: string, relation: string): string =>
	`${objectKey(kind, id)}\u0000${relation}`;

/** Each pair's verdict once its call returned. */
const verdicts = new SvelteMap<string, Verdict>();
/** The pairs asked in this page's life. Plain: asking renders nothing until the call returns. */
const asked = new Set<string>();

async function send(items: PermissionItem[]): Promise<void> {
	const result = parsed(
		await catalogJSON('/management/v1/access/my-permissions', {
			method: 'POST',
			body: JSON.stringify({
				items: items.map(({ kind, id, relations }) => ({ kind, id, relations })),
			}),
		}),
		BatchSchema,
	);
	if (!result.ok) {
		const reason = refusalReason(result.status, result.detail);
		for (const { kind, id, relations } of items)
			for (const relation of relations)
				verdicts.set(pairKey(kind, id, relation), { state: 'unanswered', reason });
		return;
	}
	const answers = new Map(result.data.results.map((r) => [objectKey(r.kind, r.id), r.permissions]));
	for (const { kind, id, relations } of items) {
		const permissions = answers.get(objectKey(kind, id));
		for (const relation of relations) {
			const allowed = permissions?.[relation];
			verdicts.set(
				pairKey(kind, id, relation),
				allowed === undefined
					? { state: 'unanswered', reason: 'the catalog did not answer this action' }
					: { state: 'answered', allowed },
			);
		}
	}
}

/**
 * Ask for every pair of `items` not asked yet in this page's life, in one call for a page of rows.
 * Call it from an effect over the rows a page shows; the verdicts arrive through {@link verdictOf}.
 */
export function judge(items: readonly PermissionItem[]): void {
	const fresh: PermissionItem[] = [];
	for (const { kind, id, relations } of items) {
		const unasked = relations.filter((r) => !asked.has(pairKey(kind, id, r)));
		if (unasked.length === 0) continue;
		for (const r of unasked) asked.add(pairKey(kind, id, r));
		fresh.push({ kind, id, relations: unasked });
	}
	for (const call of planCalls(fresh)) {
		void send(call).catch((err: unknown) => {
			const reason = err instanceof Error ? err.message : String(err);
			for (const { kind, id, relations } of call)
				for (const relation of relations)
					verdicts.set(pairKey(kind, id, relation), { state: 'unanswered', reason });
		});
	}
}

/** The verdict on `relation` over one object: pending until its call returns. Reactive. */
export function verdictOf(kind: SelfViewKind, id: string, relation: string): Verdict {
	return verdicts.get(pairKey(kind, id, relation)) ?? { state: 'pending' };
}

/** Whether a write control renders: once every relation it needs is answered, `allowed` when each
 *  is held and `refused` otherwise; `unanswered` with the reason when a needed verdict's call failed;
 *  `pending` while any is still out. Only `allowed` renders the control. */
export type Gate =
	| { state: 'pending' }
	| { state: 'allowed' }
	| { state: 'refused' }
	| { state: 'unanswered'; reason: string };

/** The gate of a write that needs every one of `relations` on the object. Reactive. */
export function gateOf(kind: SelfViewKind, id: string, relations: readonly string[]): Gate {
	let refused = false;
	for (const relation of relations) {
		const verdict = verdictOf(kind, id, relation);
		if (verdict.state === 'pending') return { state: 'pending' };
		if (verdict.state === 'unanswered') return { state: 'unanswered', reason: verdict.reason };
		if (!verdict.allowed) refused = true;
	}
	return refused ? { state: 'refused' } : { state: 'allowed' };
}
