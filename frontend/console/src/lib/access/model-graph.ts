// The authorization model as a graph of types and relations, drawn from the DSL text the catalog serves
// (`GET /management/v1/access/model`). It shows which relation can grant which, whatever tuples exist.

import type { BuiltGraph, GraphEdge, GraphNode } from './graph';

/** How one relation is satisfied. */
export type RelationEdgeKind =
	| 'assignable' // `[user]`
	| 'implies' // `or writer`
	| 'from-parent' // `or owner from parent`
	| 'requires' // `and member`
	| 'excludes'; // `but not banned`

const KIND_LABEL: Record<RelationEdgeKind, string> = {
	assignable: 'assignable',
	implies: 'implied by',
	'from-parent': 'from',
	requires: 'and',
	excludes: 'but not',
};

const relationEdgeLabel = (kind: RelationEdgeKind): string => KIND_LABEL[kind];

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

		// Everything after the bracket is the rewrite expression.
		const rest = body.replace(/\[[^\]]*\]/, ' ');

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

const typeNodeId = (type: string): string => `type:${type}`;
const relationNodeId = (type: string, relation: string): string => `rel:${type}.${relation}`;

/** The model as a graph: types in one column, their relations in the next, and each edge labelled with its
 *  operator. One column per type would be wider than `fitView` can show legibly. */
export function buildModelGraph(dsl: string): BuiltGraph {
	const parsed = parseModel(dsl);
	const nodes = new Map<string, GraphNode>();
	const edges: GraphEdge[] = [];
	const byType = new Map(parsed.map((t) => [t.name, t]));

	parsed.forEach((type) => {
		nodes.set(typeNodeId(type.name), {
			id: typeNodeId(type.name),
			fgaType: type.name,
			label: type.name,
			role: 'container',
			depth: 0,
			via: 'type',
		});
		for (const relation of type.relations) {
			const id = relationNodeId(type.name, relation.name);
			nodes.set(id, {
				id,
				fgaType: type.name,
				label: relation.name,
				// A relation no tuple can name is computed by the model, and is drawn dimmed.
				role: relation.assignable.length ? 'subject' : 'dim',
				depth: 1,
				via: relation.conditions.length ? `conditional (${relation.conditions.join(', ')})` : null,
			});
			edges.push({
				id: `${typeNodeId(type.name)}->${id}`,
				source: typeNodeId(type.name),
				target: id,
				label: '',
				onPath: false,
			});

			const link = (target: string, kind: RelationEdgeKind) => {
				const edgeId = `${id}->${target}:${kind}`;
				if (edges.some((e) => e.id === edgeId)) return;
				edges.push({
					id: edgeId,
					source: target,
					target: id,
					label: relationEdgeLabel(kind),
					onPath: kind === 'from-parent',
					condition: kind === 'excludes' ? 'excludes' : null,
				});
			};

			for (const other of relation.implies) {
				if (byType.get(type.name)?.relations.some((r) => r.name === other)) {
					link(relationNodeId(type.name, other), 'implies');
				}
			}
			for (const other of relation.requires) {
				if (byType.get(type.name)?.relations.some((r) => r.name === other)) {
					link(relationNodeId(type.name, other), 'requires');
				}
			}
			for (const other of relation.excludes) {
				if (byType.get(type.name)?.relations.some((r) => r.name === other)) {
					link(relationNodeId(type.name, other), 'excludes');
				}
			}
			// `owner from parent` reads `owner` on the types this type's `parent` may point at.
			for (const [wanted, via] of relation.fromParent) {
				const viaRelation = byType.get(type.name)?.relations.find((r) => r.name === via);
				for (const targetType of viaRelation?.assignable ?? []) {
					const bare = targetType.split('#')[0] ?? targetType;
					if (byType.get(bare)?.relations.some((r) => r.name === wanted)) {
						link(relationNodeId(bare, wanted), 'from-parent');
					}
				}
			}
		}
	});

	const nodeList = [...nodes.values()];
	const typeCounts = new Map<string, number>();
	for (const n of nodeList) typeCounts.set(n.fgaType, (typeCounts.get(n.fgaType) ?? 0) + 1);
	const relationCounts = new Map<string, number>();
	for (const e of edges) {
		if (!e.label) continue;
		relationCounts.set(e.label, (relationCounts.get(e.label) ?? 0) + 1);
	}
	return { nodes: nodeList, edges, typeCounts, relationCounts };
}

/** The relations the model defines on `type`, in the DSL's order. With `assignableOnly`, only those a tuple may
 *  name (`define x: [ ... ]`); the catalog refuses to write any other. */
export function definedRelations(dsl: string, type: string, assignableOnly = false): string[] {
	const lines = dsl.split('\n');
	const start = lines.findIndex((line) => new RegExp(`^\\s*type\\s+${type}\\s*$`).test(line));
	if (start < 0) return [];
	const define = assignableOnly
		? /^\s*define\s+([A-Za-z0-9_]+)\s*:\s*\[/
		: /^\s*define\s+([A-Za-z0-9_]+)\s*:/;
	const out: string[] = [];
	for (const line of lines.slice(start + 1)) {
		if (/^\s*type\s+\S+\s*$/.test(line)) break;
		const match = define.exec(line);
		if (match?.[1]) out.push(match[1]);
	}
	return out;
}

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
