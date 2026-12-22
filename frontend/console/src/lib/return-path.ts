/** The same-origin part of a return path, or `/` when it names another origin.
 *
 *  A return path is untrusted: it comes from a query string or through the issuer. A prefix check is not
 *  enough, because the URL parser reads `/\evil.com` and `/<TAB>/evil.com` as another host. */
export function sameOriginPath(candidate: string, origin: string = location.origin): string {
	let url: URL;
	try {
		url = new URL(candidate, origin);
	} catch {
		return '/';
	}
	return url.origin === origin ? `${url.pathname}${url.search}${url.hash}` : '/';
}
