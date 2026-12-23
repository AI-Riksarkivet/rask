import { navigating, page } from '$app/state';

/** The page, and on the workbench the table it is about, which only the query names. */
const subject = ({ pathname, searchParams }: Pick<typeof page.url, 'pathname' | 'searchParams'>) =>
	`${pathname}?${searchParams.get('table') ?? ''}`;

/** Answers whether the reader is still on the page that was open when this was called: a write can be answered after they
 *  went elsewhere, or while they are on their way, and must not take them away from there. */
export function onThisPage(): () => boolean {
	const before = subject(page.url);
	return () => subject(navigating.to?.url ?? page.url) === before;
}
