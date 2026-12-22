/** The console's door to the catalog, over `#lib/api/client.ts`. */
import type * as v from 'valibot';
import { parsed as sharedParsed, upstreamJSON, type ApiResult } from '#lib/api/client.ts';
import { CATALOG_API } from '#lib/upstreams.ts';

/** One call to the catalog, with the signed-in person's bearer. */
export function catalogJSON(path: string, init?: RequestInit): Promise<ApiResult<unknown>> {
	return upstreamJSON({ base: CATALOG_API, path, init, upstream: 'catalog' });
}

/** Parse a successful payload; one that does not fit `schema` is a 502 failure. */
export function parsed<T>(
	result: ApiResult<unknown>,
	schema: v.GenericSchema<unknown, T>,
): ApiResult<T> {
	return sharedParsed(result, schema, 'catalog');
}

/** A listing's rows: a list, or for tags and branches a map keyed by name. */
type ListingRows = unknown[] | Record<string, unknown>;

function isRecord(value: unknown): value is Record<string, unknown> {
	return value !== null && typeof value === 'object' && !Array.isArray(value);
}

/** `rows` with `more` after them; `null` when the two are not the same kind of collection. A page with no
 *  rows leaves the key out. */
function joinRows(rows: ListingRows | undefined, more: unknown): ListingRows | undefined | null {
	if (more === undefined || more === null) return rows;
	if (Array.isArray(more))
		return rows === undefined || Array.isArray(rows) ? [...(rows ?? []), ...more] : null;
	if (isRecord(more)) return rows === undefined || isRecord(rows) ? { ...rows, ...more } : null;
	return null;
}

/**
 * Every page of the listing at `path`, joined: the last page's body with all the rows under `key`. The
 * catalog pages a listing even when the caller names no `limit`, and a page may be empty while more rows
 * follow. A page that fails answers its failure, and a `page_token` that does not move is a 502.
 *
 * Reading stops once a list holds `enough` rows; the body then keeps the `page_token` of what is left.
 */
export async function catalogListing(
	path: string,
	key: string,
	{ init, enough = Infinity }: { init?: RequestInit; enough?: number } = {},
): Promise<ApiResult<Record<string, unknown>>> {
	const drift = (detail: string): ApiResult<Record<string, unknown>> => ({
		ok: false,
		status: 502,
		detail: `catalog listing ${path}: ${detail}`,
	});
	let rows: ListingRows | undefined;
	let token: string | undefined;
	for (;;) {
		const at =
			token === undefined
				? path
				: `${path}${path.includes('?') ? '&' : '?'}page_token=${encodeURIComponent(token)}`;
		const page = await catalogJSON(at, init);
		if (!page.ok) return page;
		if (!isRecord(page.data)) return drift('a page is not an object');
		const { page_token: next, ...body } = page.data;
		const joined = joinRows(rows, body[key]);
		if (joined === null) return drift(`the pages' ${key} are not one kind of collection`);
		rows = joined;
		if (typeof next !== 'string' || next === '') {
			return { ok: true, data: rows === undefined ? body : { ...body, [key]: rows } };
		}
		if (Array.isArray(rows) && rows.length >= enough)
			return { ok: true, data: { ...page.data, [key]: rows } };
		if (next === token) return drift(`page_token ${next} did not move`);
		token = next;
	}
}
