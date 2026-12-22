import { DELIMITER } from '#lib/api/identifiers.ts';

/** Why a level of the tree could not be read. */
export function failedRead(failure: { status: number }): string {
	if (failure.status === 0) return 'the catalog could not be reached';
	if (failure.status === 403 || failure.status === 404) return 'not visible to you';
	return `HTTP ${failure.status}`;
}

export type TreeKind = 'warehouse' | 'namespace' | 'table';

const PREFIX: Record<TreeKind, string> = { warehouse: 'w:', namespace: 'n:', table: 't:' };

/** A row's id in the tree. It holds the kind, because a table and a namespace may have the same catalog id. */
export function nodeOf(kind: TreeKind, id: string): string {
	return PREFIX[kind] + id;
}

/** The catalog id of a row. */
export function idOf(node: string): string {
	return node.slice(2);
}

export function isNamespace(node: string): boolean {
	return node.startsWith(PREFIX.namespace);
}

/** The row of the page with these route parameters; `null` for a page that is about no row. */
export function rowOf(params: Partial<Record<string, string>> | null | undefined): string | null {
	for (const kind of ['table', 'namespace', 'warehouse'] as const) {
		const id = params?.[kind];
		if (id !== undefined) return nodeOf(kind, id);
	}
	return null;
}

/** The rows above a row, from the top. */
export function ancestorNodes(node: string | null): string[] {
	if (node === null) return [];
	const segments = idOf(node).split(DELIMITER);
	return segments
		.slice(0, -1)
		.map((_, i) =>
			i === 0
				? nodeOf('warehouse', segments[0]!)
				: nodeOf('namespace', segments.slice(0, i + 1).join(DELIMITER)),
		);
}
