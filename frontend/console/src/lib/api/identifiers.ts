/**
 * The catalog's identifier grammar. An id names its whole path: `acme-wh$bronze$pages` is the table `pages`
 * in the namespace `bronze` of the warehouse `acme-wh`. One segment is a warehouse, a namespace has at least
 * two and a table at least three (ADR 0206).
 *
 * The root namespace, which the catalog writes as a bare `$`, is no input to any of these functions.
 */

/** The same constant as `lakehouse.naming.CATALOG_DELIMITER`, which no setting changes. */
export const DELIMITER = '$';

/** The warehouse an id lies in: its first segment. A warehouse's id is its own. */
export function warehouseOf(id: string): string {
	const cut = id.indexOf(DELIMITER);
	return cut < 0 ? id : id.slice(0, cut);
}

export function childId(parent: string, name: string): string {
	return `${parent}${DELIMITER}${name}`;
}

/**
 * The namespace that holds an object: every segment but the last. A one-segment id answers itself, which
 * serves for grouping rows only; use {@link parentNamespaceOrNull} for an id handed to authorization.
 */
export function parentNamespace(id: string): string {
	return id.includes(DELIMITER) ? id.slice(0, id.lastIndexOf(DELIMITER)) : id;
}

/** The namespace that holds an object, or `null` for a one-segment id. The same rule as the lakehouse's
 *  `fga_ids.parent_namespace_id`, whose answer the authorization checks are keyed on. */
export function parentNamespaceOrNull(id: string): string | null {
	return id.includes(DELIMITER) ? id.slice(0, id.lastIndexOf(DELIMITER)) : null;
}

/** The namespaces an object lies in, innermost first. Its warehouse is not among them. */
export function namespacesAbove(id: string): string[] {
	const segments = id.split(DELIMITER);
	return segments.slice(2).map((_, i) => segments.slice(0, -1 - i).join(DELIMITER));
}

/** An object's own name: its id's last segment. */
export function leafSegment(id: string): string {
	return id.includes(DELIMITER) ? id.slice(id.lastIndexOf(DELIMITER) + 1) : id;
}

/** The `<namespace>$` prefix of an id, or `''` when it has one segment. */
export function namespacePrefix(id: string): string {
	return id.includes(DELIMITER) ? id.slice(0, id.lastIndexOf(DELIMITER) + 1) : '';
}
