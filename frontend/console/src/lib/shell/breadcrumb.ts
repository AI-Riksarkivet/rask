import { capitalised } from '#lib/capitalised.ts';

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
	if (!/^[a-z][a-z-]*$/.test(decoded)) return decoded;
	return capitalised(decoded.replace(/-/g, ' '));
}

/**
 * One crumb for each segment of the path, its `id` and `href` the path up to there.
 *
 * `routeId` is the route that matched, such as `/projects/[project]`. A segment that it names as a parameter is a
 * catalog name and is shown as written, and so is every segment from a rest parameter on; the others are capitalised.
 * A route with an optional parameter is not supported.
 */
export function pathCrumbs(pathname: string, routeId: string | null = null): Crumb[] {
	const segs = pathname.split('/').filter(Boolean);
	const routeSegs = routeId?.split('/').filter(Boolean) ?? [];
	const rest = routeSegs.findIndex((seg) => seg.startsWith('[...'));
	return segs.map((seg, i) => {
		const id = segs.slice(0, i + 1).join('/');
		const named = routeSegs[i]?.startsWith('[') || (rest !== -1 && i >= rest);
		const label = named ? decode(seg) : humanise(seg);
		return { id, label, href: `/${id}` };
	});
}
