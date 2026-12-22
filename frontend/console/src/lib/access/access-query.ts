// The access view's three questions: what can this subject do (list-objects), who can do this (list-users),
// and why (check and expand).

import { namedObject } from '../access';
import { checkAccess, expand, listObjects, listUsers } from '../remote/access.api';
import { storeSubject } from './principal.ts';
import { type BuiltGraph, buildNeighbourhood, type QueryKind, walkDerivation } from './graph';

/** Said where the store cut a list short, which does not tell whether anything is missing. */
const MAY_BE_MORE = '. The list may be incomplete: there may be more';

export type Verdict = { allowed: boolean; user: string; relation: string; object: string };

export type QueryInput = {
	user: string;
	relation: string;
	object: string;
	objectType: string;
	depth: number;
};

export type QueryOutcome =
	| { ok: false; status: number; detail: string }
	| {
			ok: true;
			/** The names the answer gave its table and namespace objects (`table:<uuid>` → `db$t`). */
			names: ReadonlyMap<string, string>;
			answer: BuiltGraph | null;
			verdict: Verdict | null;
			chain: string[];
			/** The node the canvas centres on, or `null` to keep the current one. */
			seed: string | null;
			selected: string;
			/** Shown beside a verdict whose derivation could not be read. */
			note: string | null;
	  };

/** Ask one question. A name in `storeNames` wins over the one the answer gives the same object. */
export async function askAccess(
	kind: QueryKind,
	input: QueryInput,
	storeNames: ReadonlyMap<string, string>,
): Promise<QueryOutcome> {
	const shownWith =
		(names: ReadonlyMap<string, string>) =>
		(id: string): string =>
			namedObject(id, storeNames.get(id) ?? names.get(id));
	if (kind === 'what') return askWhat(input);
	if (kind === 'who') return askWho(input, shownWith);
	return askWhy(input, shownWith);
}

async function askWhat(input: QueryInput): Promise<QueryOutcome> {
	const res = await listObjects({
		user: input.user.trim(),
		relation: input.relation.trim(),
		type: input.objectType.trim(),
	});
	if (!res.ok) return res;
	const parsed = res.data;
	return {
		ok: true,
		names: new Map(Object.entries(parsed.names)),
		answer: buildNeighbourhood(
			parsed.user,
			parsed.objects.map((o) => ({ user: parsed.user, relation: parsed.relation, object: o })),
		),
		verdict: null,
		chain: [
			`${parsed.user} holds ${parsed.relation} on ${parsed.objects.length} ${parsed.type} object(s)` +
				(parsed.truncated ? MAY_BE_MORE : ''),
		],
		seed: parsed.user,
		selected: parsed.user,
		note: null,
	};
}

type ShownWith = (names: ReadonlyMap<string, string>) => (id: string) => string;

/** A listed person as the graph names them: the catalog lists bare principal keys, and `*` for everyone. */
const storedUser = (key: string): string => (key === '*' ? 'user:*' : storeSubject(key));

async function askWho(input: QueryInput, shownWith: ShownWith): Promise<QueryOutcome> {
	const res = await listUsers({ object: input.object.trim(), relation: input.relation.trim() });
	if (!res.ok) return res;
	const parsed = res.data;
	const names = parsed.name ? new Map([[parsed.object, parsed.name]]) : new Map<string, string>();
	return {
		ok: true,
		names,
		answer: buildNeighbourhood(
			parsed.object,
			parsed.users.map((u) => ({
				user: storedUser(u),
				relation: parsed.relation,
				object: parsed.object,
			})),
		),
		verdict: null,
		chain: [
			`${parsed.users.length} subject(s) hold ${parsed.relation} on ${shownWith(names)(parsed.object)}` +
				(parsed.truncated ? MAY_BE_MORE : ''),
		],
		seed: parsed.object,
		selected: parsed.object,
		note: null,
	};
}

async function askWhy(input: QueryInput, shownWith: ShownWith): Promise<QueryOutcome> {
	const triple = {
		user: input.user.trim(),
		relation: input.relation.trim(),
		object: input.object.trim(),
	};
	const [checkRes, expandRes] = await Promise.all([
		checkAccess(triple),
		expand({ object: triple.object, relation: triple.relation, depth: input.depth }),
	]);
	if (!checkRes.ok) return checkRes;
	const probed = checkRes.data;
	// The catalog resolved the name asked to the uuid object it checked.
	const names = probed.checked.name
		? new Map([[probed.checked.object, probed.checked.name]])
		: new Map<string, string>();
	const verdict: Verdict = {
		allowed: probed.allowed,
		user: probed.checked.user,
		relation: probed.checked.relation,
		object: probed.checked.object,
	};
	const base = { ok: true as const, names, verdict, selected: probed.checked.object };
	if (!expandRes.ok) {
		return {
			...base,
			answer: null,
			chain: [],
			seed: null,
			note: 'The verdict is live, but the derivation could not be read.',
		};
	}
	const parsed = expandRes.data;
	const answer = walkDerivation(parsed.tree, parsed.object, parsed.relation);
	const shown = shownWith(names);
	return {
		...base,
		answer,
		chain: answer.edges
			.filter((e) => e.onPath)
			.map((e) => `${shown(e.source)} → ${shown(e.target)} (${e.label})`),
		seed: parsed.object,
		note: null,
	};
}
