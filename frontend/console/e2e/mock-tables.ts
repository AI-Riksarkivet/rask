// The table search of both mock catalogs, `GET /management/v1/tables`. A test sets the estate's tables as the answer of
// that path, by name: `{tables, hidden?, protected?}`. A `{status, body}` is answered as it is.

import { labelsOf } from './mock-labels';

export const TABLES_PATH = '/management/v1/tables';

/** `hidden` are tables the reader may not see: they take room on a page and are not in the answer. */
export type Estate = { tables: string[]; hidden?: string[]; protected?: string[] };

/** How many tables one request looks at. Small, so that a page which stops at a short or empty page fails its test. */
const LOOKED_AT = 20;

/** A table's uuid, the same for the same name. */
function uuidOf(name: string): string {
	let hash = 0;
	for (const char of name) hash = (hash * 31 + (char.codePointAt(0) ?? 0)) % 0xffffffffffff;
	return `00000000-0000-4000-8000-${hash.toString(16).padStart(12, '0')}`;
}

export function tablesDoor(url: URL, estate: unknown, bearer = ''): Response {
	const { status, body } = estate as { status?: unknown; body?: unknown };
	if (typeof status === 'number') return Response.json(body ?? {}, { status });
	const { tables, hidden = [], protected: kept = [] } = estate as Estate;
	const wanted = (name: string): string | null => url.searchParams.get(name);
	const [warehouse, namespace, label, after] = [
		wanted('warehouse'),
		wanted('namespace'),
		wanted('label'),
		wanted('page_token'),
	];
	const q = wanted('q')?.toLowerCase();
	const limit = Number(wanted('limit') ?? '1000');
	const candidates = [...tables, ...hidden]
		.filter(
			(name) =>
				(warehouse === null || name.startsWith(`${warehouse}$`)) &&
				(namespace === null || name.startsWith(`${namespace}$`)) &&
				(label === null || label in labelsOf(bearer, 'table', name)) &&
				(q === undefined || name.toLowerCase().includes(q) || uuidOf(name) === q),
		)
		.sort()
		.filter((name) => after === null || name > after);
	const page = candidates.slice(0, Math.min(LOOKED_AT, limit));
	return Response.json({
		tables: page
			.filter((name) => !hidden.includes(name))
			.map((name) => ({ name, uuid: uuidOf(name), protected: kept.includes(name) })),
		page_token: candidates.length > page.length ? page.at(-1) : null,
	});
}
