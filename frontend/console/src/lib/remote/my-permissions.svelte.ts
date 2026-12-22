/**
 * What the signed-in person may do on the objects a page shows. Ask with `judge` and show a write control only when
 * `gateOf` answers `allowed`. Each question is asked once and its answer kept until the page is loaded again, so a grant
 * made meanwhile does not show.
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

export type Verdict =
	| { state: 'pending' }
	| { state: 'answered'; allowed: boolean }
	| { state: 'unanswered'; reason: string };

const objectKey = (kind: SelfViewKind, id: string): string => `${kind}\u0000${id}`;
const pairKey = (kind: SelfViewKind, id: string, relation: string): string =>
	`${objectKey(kind, id)}\u0000${relation}`;

const verdicts = new SvelteMap<string, Verdict>();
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

/** Asks for what was not asked yet. Call it from an effect over the rows on screen. */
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

export function verdictOf(kind: SelfViewKind, id: string, relation: string): Verdict {
	return verdicts.get(pairKey(kind, id, relation)) ?? { state: 'pending' };
}

/** `unanswered` means that the call failed. */
export type Gate =
	| { state: 'pending' }
	| { state: 'allowed' }
	| { state: 'refused' }
	| { state: 'unanswered'; reason: string };

/** Whether the reader may make a write that needs every one of `relations` on the object. */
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
