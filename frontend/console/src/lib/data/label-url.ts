import { goto } from '$app/navigation';
import { LABEL_PARAM } from './labels.ts';

/** Opens `url` filtered to the objects carrying `label` (`''`: any label), as a new history entry. Every other
 *  parameter is kept. */
export function showLabel(url: { readonly href: string }, label: string): Promise<void> {
	const next = new URL(url.href);
	if (label) next.searchParams.set(LABEL_PARAM, label);
	else next.searchParams.delete(LABEL_PARAM);
	return goto(`${next.pathname}${next.search}`);
}
