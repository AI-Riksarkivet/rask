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

/** The objects that hold `id`, outermost first. An ancestor's `read` answers ok only when the reader may see it. */
export function ancestorReads(scope: Scope, kind: ObjectKind, id: string): Ancestor[] {
	const out: Ancestor[] = [];
	if (scope !== null)
		out.push({
			label: 'project',
			name: scope,
			href: projectHref(scope),
			read: fetchProject(scope),
		});
	// An id of one segment is a warehouse.
	if (kind === 'warehouse' || !id.includes(DELIMITER)) return out;
	const warehouse = warehouseOf(id);
	// The estate's own warehouse has no record, so it is described as a namespace.
	out.push({
		label: 'warehouse',
		name: warehouse,
		href: warehouseHref(scope, warehouse),
		read: scope === null ? describeNamespace(warehouse) : fetchWarehouse(warehouse),
	});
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
