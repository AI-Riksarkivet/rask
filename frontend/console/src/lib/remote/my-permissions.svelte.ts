/**
 * What the signed-in person may do on the objects a page shows: `gatesFor` for one object, `judge` and `gateOf` for the
 * rows of a list. Show a write control only when its gate is `allowed`. Each question is asked once and its answer kept
 * until the page is loaded again, so a grant made meanwhile does not show; `fetchRights` asks again. An answer tells the
 * reader's rights and not the object's state: the catalog can still refuse the write, as it does in a deactivated
 * warehouse.
 */
import * as v from 'valibot';
import { SvelteMap, SvelteSet } from 'svelte/reactivity';
import type { ApiFailure, ApiResult } from '#lib/api/client.ts';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { planCalls, type PermissionItem } from '#lib/access/my-permissions.ts';
import { query } from '#lib/reads.svelte.ts';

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

/** Whether the reader holds an action. `unanswered` means that the call failed: `OutOfDate.svelte` says so and asks
 *  again. */
export type Gate = 'pending' | 'allowed' | 'refused' | 'unanswered';

/** `uuid` names a dropped object, whose name another one may have by now. */
type Named = Pick<PermissionItem, 'kind' | 'id' | 'uuid'>;

/** An object asked about without `relations` is answered every action of its kind. */
type Asked = Named & Partial<Pick<PermissionItem, 'relations'>>;

const objectKey = ({ kind, id, uuid }: Named): string => [kind, id, uuid ?? ''].join('\u0000');
const pairKey = (object: Named, relation: string): string =>
	`${objectKey(object)}\u0000${relation}`;

/** What the reader may do on each object asked about; an action that was not asked is absent. */
export type Rights = ReadonlyMap<string, Readonly<Record<string, boolean>>>;

export const rightsOn = (rights: Rights, object: Named): Readonly<Record<string, boolean>> =>
	rights.get(objectKey(object)) ?? {};

/** One request, which must keep to the limits of `planCalls`. */
export const fetchRights = query(
	'unchecked',
	async (items: readonly Asked[]): Promise<ApiResult<Rights>> => {
		const result = parsed(
			await catalogJSON('/management/v1/access/my-permissions', {
				method: 'POST',
				body: JSON.stringify({
					items: items.map(({ kind, id, uuid, relations }) => ({ kind, id, uuid, relations })),
				}),
			}),
			BatchSchema,
		);
		if (!result.ok) return result;
		const rights = result.data.results.map(
			({ kind, id, uuid, permissions }) =>
				[objectKey({ kind, id, uuid: uuid ?? undefined }), permissions] as const,
		);
		return { ...result, data: new Map(rights) };
	},
);
type Question = ReturnType<typeof fetchRights>;

const questions = new SvelteSet<Question>();
/** The question that asks each pair. */
const asked = new SvelteMap<string, Question>();

/** Where authorization is off the catalog answers 406 and allows everything. */
const allowsAll = ({ current }: Question): boolean =>
	current?.ok === false && current.status === 406;
const failed = (question: Question): boolean =>
	question.error !== undefined || (question.current?.ok === false && !allowsAll(question));

/** The questions whose call failed. */
export const unanswered = (): Question[] => [...questions].filter(failed);

/** What the effects of this moment want to know. */
let waiting: PermissionItem[] = [];

function ask(): void {
	const fresh = new Map<string, PermissionItem>();
	for (const item of waiting) {
		const known = fresh.get(objectKey(item))?.relations ?? [];
		const relations = item.relations.filter(
			(r) => !known.includes(r) && !asked.has(pairKey(item, r)),
		);
		if (relations.length > 0)
			fresh.set(objectKey(item), { ...item, relations: [...known, ...relations] });
	}
	waiting = [];
	for (const call of planCalls([...fresh.values()])) {
		const question = fetchRights(call);
		questions.add(question);
		for (const item of call)
			for (const relation of item.relations) asked.set(pairKey(item, relation), question);
	}
}

/** Asks for what was not asked yet, together with what other components ask in the same moment. Call it from an effect
 *  over the rows on screen. */
export function judge(items: readonly PermissionItem[]): void {
	if (waiting.length === 0) queueMicrotask(ask);
	waiting.push(...items);
}

export function gateOf(object: Named, relation: string): Gate {
	const question = asked.get(pairKey(object, relation));
	if (question === undefined) return 'pending';
	if (failed(question)) return 'unanswered';
	if (allowsAll(question)) return 'allowed';
	if (!question.current?.ok) return 'pending';
	return question.current.data.get(objectKey(object))?.[relation] ? 'allowed' : 'refused';
}

/** Stands for the answer of a door that would refuse the reader. It is not asked, because the catalog keeps a record of
 *  each refusal. */
export const REFUSED: ApiFailure = { ok: false, status: 403, detail: '' };

type Read<T> = { readonly current: ApiResult<T> | undefined; refresh: () => Promise<unknown> };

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
		return named === null ? 'pending' : gateOf(named, relation);
	};
	return {
		of,
		may: (relation: R): boolean => of(relation) === 'allowed',
		/** A read that needs the right, sent only where the reader has it. Where the rights could not be read, the door
		 *  answers for itself. */
		read: <T>(relation: R, start: () => Read<T> | null) => {
			const gate = $derived(of(relation));
			const sent = $derived(gate === 'allowed' || gate === 'unanswered' ? start() : null);
			const answer = $derived(gate === 'refused' ? REFUSED : sent?.current);
			return {
				get current(): ApiResult<T> | undefined {
					return answer;
				},
				refresh: async (): Promise<void> => void (await sent?.refresh()),
			};
		},
	};
}
