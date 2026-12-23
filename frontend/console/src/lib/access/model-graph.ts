// The authorization model as the catalog serves it, in OpenFGA's DSL (`GET /management/v1/access/model`): what it defines
// on each type, and what gives a relation, whatever tuples exist.

import { countFacets, type BuiltGraph, type GraphEdge, type GraphNode } from './graph';

/** How one relation is satisfied. */
export type RelationEdgeKind =
	| 'implies' // `or writer`
	| 'from-parent' // `or owner from parent`
	| 'requires' // `and member`
	| 'excludes'; // `but not banned`

const KIND_LABEL: Record<RelationEdgeKind, string> = {
	// The arrow says it, and for the second the node it comes from.
	implies: '',
	'from-parent': '',
	requires: 'and',
	excludes: 'but not',
};

export type ParsedRelation = {
	name: string;
	/** Types a direct tuple may name, e.g. `['user', 'role#assignee']`. Empty ⇒ derived only. */
	assignable: string[];
	/** Same-object rungs this relation inherits from (`or owner`). */
	implies: string[];
	/** `owner from parent` is `['owner', 'parent']`. */
	fromParent: [string, string][];
	requires: string[];
	excludes: string[];
	/** Conditions a direct tuple may carry: `[user with non_expired_grant]`. */
	conditions: string[];
};

export type ParsedType = {
	name: string;
	relations: ParsedRelation[];
};

const EMPTY_RELATION = (name: string): ParsedRelation => ({
	name,
	assignable: [],
	implies: [],
	fromParent: [],
	requires: [],
	excludes: [],
	conditions: [],
});

/** Parse the OpenFGA DSL. A clause it does not know is skipped, so new syntax leaves the graph incomplete
 *  without an error. */
function parseModel(dsl: string): ParsedType[] {
	const types: ParsedType[] = [];
	let current: ParsedType | null = null;

	for (const raw of dsl.split('\n')) {
		// A `#` starts a comment only after whitespace or at the line's start: `role#assignee` holds one too.
		const line = raw.replace(/(^|\s)#.*$/, '$1').trimEnd();
		const typeMatch = /^type\s+(\S+)\s*$/.exec(line.trim());
		if (typeMatch?.[1]) {
			current = { name: typeMatch[1], relations: [] };
			types.push(current);
			continue;
		}
		// A `condition` block ends the type section; nothing after it is a relation.
		if (/^condition\s+/.test(line.trim())) {
			current = null;
			continue;
		}
		const defineMatch = /^\s*define\s+([A-Za-z0-9_]+)\s*:\s*(.+)$/.exec(line);
		if (!defineMatch || !current) continue;

		const [, name, body] = defineMatch;
		if (!name || !body) continue;
		const relation = EMPTY_RELATION(name);

		// `[user, role#assignee, user with non_expired_grant]`
		const bracket = /\[([^\]]*)\]/.exec(body);
		if (bracket?.[1]) {
			for (const entry of bracket[1]
				.split(',')
				.map((e) => e.trim())
				.filter(Boolean)) {
				const [subject, condition] = entry.split(/\s+with\s+/).map((x) => x.trim());
				if (!subject) continue;
				if (!relation.assignable.includes(subject)) relation.assignable.push(subject);
				if (condition && !relation.conditions.includes(condition))
					relation.conditions.push(condition);
			}
		}

		// Everything after the bracket is the rewrite expression. Its parentheses go: which operands an `and` joins is not
		// kept, but each of them is.
		const rest = body.replace(/\[[^\]]*\]/, ' ').replace(/[()]/g, ' ');

		// `but not X` goes first, or its operand would be read as one of the `or` or `and` before it.
		for (const m of rest.matchAll(/\bbut\s+not\s+([A-Za-z0-9_]+)/g)) {
			if (m[1] && !relation.excludes.includes(m[1])) relation.excludes.push(m[1]);
		}
		const withoutExclusions = rest.replace(/\bbut\s+not\s+[A-Za-z0-9_]+/g, ' ');

		// `X from Y` goes before the bare rungs, or `owner from parent` would also imply this object's `owner`.
		for (const m of withoutExclusions.matchAll(/\b([A-Za-z0-9_]+)\s+from\s+([A-Za-z0-9_]+)/g)) {
			if (m[1] && m[2]) relation.fromParent.push([m[1], m[2]]);
		}
		const withoutFrom = withoutExclusions.replace(/\b[A-Za-z0-9_]+\s+from\s+[A-Za-z0-9_]+/g, ' ');

		for (const m of withoutFrom.matchAll(/\band\s+([A-Za-z0-9_]+)/g)) {
			if (m[1] && !relation.requires.includes(m[1])) relation.requires.push(m[1]);
		}
		const withoutAnd = withoutFrom.replace(/\band\s+[A-Za-z0-9_]+/g, ' ');
		for (const token of withoutAnd.split(/\bor\b/).map((t) => t.trim())) {
			const m = /^([A-Za-z0-9_]+)$/.exec(token);
			if (m?.[1] && !relation.implies.includes(m[1])) relation.implies.push(m[1]);
		}

		current.relations.push(relation);
	}
	return types;
}

/** The node of a relation of a type. */
export const relationNodeId = (type: string, relation: string): string => `${type}.${relation}`;

/** A relation of what holds the object, apart from the object's own: a namespace may lie in a namespace. */
const ABOVE = 'above:';
export const isAbove = (node: string): boolean => node.startsWith(ABOVE);

/** What gives one relation of a type: the relations of that type that lead to it, and those of what holds the object. */
export function buildModelGraph(dsl: string, name: string, wanted: string): BuiltGraph {
	const parsed = parseModel(dsl);
	const relations = new Map(
		parsed.flatMap((type) =>
			type.relations.map((r) => [relationNodeId(type.name, r.name), { type: type.name, ...r }]),
		),
	);
	const own = new Map(parsed.find((t) => t.name === name)?.relations.map((r) => [r.name, r]));
	const edges = new Map<string, GraphEdge>();
	const reached = new Set(own.has(wanted) ? [wanted] : []);
	// A set is walked over what is added to it on the way.
	for (const reading of reached) {
		const relation = own.get(reading);
		if (relation === undefined) continue;
		const target = relationNodeId(name, reading);
		const link = (source: string, kind: RelationEdgeKind) => {
			const id = `${source}->${target}:${kind}`;
			edges.set(id, {
				id,
				source,
				target,
				label: KIND_LABEL[kind],
				kind: 'structural',
				strong: kind === 'from-parent',
				condition: kind === 'excludes' ? 'excludes' : null,
			});
		};
		const linkOwn = (others: readonly string[], kind: RelationEdgeKind) => {
			for (const other of others)
				if (own.has(other)) {
					link(relationNodeId(name, other), kind);
					reached.add(other);
				}
		};
		linkOwn(relation.implies, 'implies');
		linkOwn(relation.requires, 'requires');
		linkOwn(relation.excludes, 'excludes');
		// `owner from parent` reads `owner` on the types this type's `parent` may point at.
		for (const [read, via] of relation.fromParent)
			for (const container of own.get(via)?.assignable ?? []) {
				const source = relationNodeId(container.split('#')[0] ?? container, read);
				if (relations.has(source)) link(ABOVE + source, 'from-parent');
			}
	}
	const drawn = [...edges.values()];
	const ids = new Set([
		...[...reached].map((relation) => relationNodeId(name, relation)),
		...drawn.map((e) => e.source),
	]);
	const nodes = [...ids].flatMap((id): GraphNode[] => {
		const relation = relations.get(isAbove(id) ? id.slice(ABOVE.length) : id);
		if (relation === undefined) return [];
		return [
			{
				id,
				fgaType: relation.type,
				label: relation.name,
				// A relation that no grant can name is worked out by the model.
				role:
					id === relationNodeId(name, wanted)
						? 'focus'
						: relation.assignable.length > 0
							? 'plain'
							: 'dim',
				via:
					relation.conditions.length > 0
						? `a grant of it can end by itself (${relation.conditions.join(', ')})`
						: null,
			},
		];
	});
	return { nodes, edges: drawn, ...countFacets(nodes, drawn) };
}

/** A relation's own line of the model. */
export const definitionOf = (dsl: string, type: string, relation: string): string | null => {
	const from = dsl
		.split('\n')
		.findIndex((line) => new RegExp(`^type\\s+${type}\\s*$`).test(line.trim()));
	const line = dsl
		.split('\n')
		.slice(from + 1)
		.find((l) => new RegExp(`^\\s*define\\s+${relation}\\s*:`).test(l));
	return from < 0 ? null : (line?.trim() ?? null);
};

const relationsOf = (dsl: string, type: string): ParsedRelation[] =>
	parseModel(dsl).find((t) => t.name === type)?.relations ?? [];

/** The relations the model defines on a type, in the DSL's order. */
export const definedRelations = (dsl: string, type: string): string[] =>
	relationsOf(dsl, type).map((r) => r.name);

/** The levels of a type that a person or a role can be granted, each with the conditions such a grant may carry. */
export const grantableLevels = (
	dsl: string,
	type: string,
): Pick<ParsedRelation, 'name' | 'conditions'>[] =>
	relationsOf(dsl, type).filter((r) =>
		r.assignable.some((subject) => subject === 'user' || subject === 'role#assignee'),
	);

/** One way a stored tuple may name a subject: as itself (`relation` null, `user:alice`) or as one of its
 *  usersets (`role:x#assignee`), on the object types whose relations admit that form. */
export type SubjectForm = { relation: string | null; objectTypes: string[] };

/** The forms a subject of `type` may take in a stored tuple: what to ask the tuples door for to find
 *  everything a node holds directly. */
export function subjectForms(dsl: string, type: string): SubjectForm[] {
	const forms = new Map<string | null, Set<string>>();
	for (const object of parseModel(dsl)) {
		for (const relation of object.relations) {
			for (const entry of relation.assignable) {
				const [subjectType, userset] = entry.split(' ')[0]?.split('#') ?? [];
				if (subjectType?.replace(/:\*$/, '') !== type) continue;
				const form = userset ?? null;
				const types = forms.get(form) ?? new Set<string>();
				types.add(object.name);
				forms.set(form, types);
			}
		}
	}
	return [...forms].map(([relation, types]) => ({ relation, objectTypes: [...types].sort() }));
}
