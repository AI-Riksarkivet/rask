// The ancestors of a catalog object, each with the read that says whether it exists for the reader: the project in
// the URL by its record, the warehouse by its record (the estate's own, which has none, by its describe), each
// namespace above by its describe. A missing object's page links only those whose read answered.
import { DELIMITER, warehouseOf } from '#lib/api/identifiers.ts';
import { catalogPath } from '#lib/catalog-trail.ts';
import { describeNamespace } from '#lib/data/remote/namespace.api.ts';
import { fetchWarehouse } from '#lib/data/remote/warehouses.api.ts';
import { fetchProject } from '#lib/remote/warehouses.api.ts';
import {
	namespaceHref,
	projectHref,
	warehouseHref,
	type ObjectKind,
	type Scope,
} from '#lib/scope.ts';

export type Ancestor = {
	label: string;
	name: string;
	href: string;
	read: { current: { ok: boolean } | undefined };
};

/** The ancestors of `id`, outermost first, each with the read of its existence. */
export function ancestorReads(scope: Scope, kind: ObjectKind, id: string): Ancestor[] {
	const out: Ancestor[] = [];
	if (scope !== null)
		out.push({
			label: 'project',
			name: scope,
			href: projectHref(scope),
			read: fetchProject(scope),
		});
	// A one-segment id is the warehouse itself (ADR 0206): it has no ancestor but its project.
	if (kind === 'warehouse' || !id.includes(DELIMITER)) return out;
	const warehouse = warehouseOf(id);
	out.push({
		label: 'warehouse',
		name: warehouse,
		href: warehouseHref(scope, warehouse),
		read: scope === null ? describeNamespace(warehouse) : fetchWarehouse(warehouse),
	});
	// Every namespace between the warehouse and the object itself, outermost first.
	const segments = id.split(DELIMITER);
	for (let depth = 2; depth < segments.length; depth += 1) {
		const ns = segments.slice(0, depth).join(DELIMITER);
		out.push({
			label: 'namespace',
			name: catalogPath(ns),
			href: namespaceHref(scope, ns),
			read: describeNamespace(ns),
		});
	}
	return out;
}
