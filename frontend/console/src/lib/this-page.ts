import { page } from '$app/state';

/** Answers whether the reader is still on the page that was open when this was called: a write can be answered after they
 *  went elsewhere, and must not take them away from there. */
export function onThisPage(): () => boolean {
	const { pathname } = page.url;
	return () => page.url.pathname === pathname;
}
