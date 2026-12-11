/**
 * The label filter of a list on its page, kept in the URL (`?label=<name>`) so a reload and a shared link
 * show the same rows. A list mounted elsewhere (a workbench panel) keeps it in its own state instead.
 */
import { goto } from '$app/navigation';
import { LABEL_PARAM } from './labels.ts';

/** Show the page at `url` filtered to the objects carrying `label` (`''`: any label), as a history entry
 *  of its own, so Back returns to the rows as they were; every other parameter is kept. */
export function showLabel(url: { readonly href: string }, label: string): Promise<void> {
	const next = new URL(url.href);
	if (label) next.searchParams.set(LABEL_PARAM, label);
	else next.searchParams.delete(LABEL_PARAM);
	return goto(`${next.pathname}${next.search}`);
}
