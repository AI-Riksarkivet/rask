export type Crumb = {
	id: string;
	label: string;
	href: string;
};

/** `page: false` marks a path without a page, such as `/admin`, which is shown as plain text. */
export type ShellCrumb = Crumb & { page: boolean };

/** `decodeURIComponent` throws on a malformed escape such as a lone `%`; the segment is then shown as it is. */
function decode(seg: string): string {
	try {
		return decodeURIComponent(seg);
	} catch {
		return seg;
	}
}

/** `api-docs` becomes "Api docs". */
function humanise(seg: string): string {
	const decoded = decode(seg);
	// Anything but lowercase words and dashes is an identifier. This matters on a 404, where no route says which
	// segments are parameters.
	if (!/^[a-z][a-z-]*$/.test(decoded)) return decoded;
	const spaced = decoded.replace(/-/g, ' ');
	return spaced[0]!.toUpperCase() + spaced.slice(1);
}

/**
 * One crumb for each segment of the path, its `id` and `href` the path up to there.
 *
 * `routeId` is the route that matched, such as `/projects/[project]`. A segment that it names as a parameter is a
 * catalog name and is shown as written; the others are capitalised. A route with a rest or an optional parameter is not
 * supported.
 */
export function pathCrumbs(pathname: string, routeId: string | null = null): Crumb[] {
	const segs = pathname.split('/').filter(Boolean);
	const routeSegs = routeId?.split('/').filter(Boolean) ?? [];
	return segs.map((seg, i) => {
		const id = segs.slice(0, i + 1).join('/');
		const label = routeSegs[i]?.startsWith('[') ? decode(seg) : humanise(seg);
		return { id, label, href: `/${id}` };
	});
}
