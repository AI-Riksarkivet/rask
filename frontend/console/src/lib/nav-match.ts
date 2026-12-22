/** `p` without its trailing slash; the root stays "/". */
export const norm = (p: string) => (p.length > 1 && p.endsWith('/') ? p.slice(0, -1) : p);

/** Active when the path is `href` or nested under it. */
export const seg = (href: string) => (p: string) =>
	norm(p) === href || norm(p).startsWith(href + '/');

/** Active on `href` alone, for a row whose href prefixes other rows'. */
export const exact = (href: string) => (p: string) => norm(p) === href;

/** Active when the path is any of the prefixes or nested under one. */
export const under =
	(...prefixes: string[]) =>
	(p: string) =>
		prefixes.some((pre) => norm(p) === pre || norm(p).startsWith(pre + '/'));
