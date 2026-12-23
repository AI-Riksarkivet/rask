import type { Attachment } from 'svelte/attachments';
import { on } from 'svelte/events';

/** Keeps from the rows of a table inside the element the clicks that are not meant to open one: the end of a drag that
 *  selected text, and a click with a key held. */
export const plainClicksOnly: Attachment<HTMLElement> = (element) =>
	on(
		element,
		'click',
		(event) => {
			if ((event.target as Element).closest('a, button') !== null) return;
			const selecting = element.ownerDocument.getSelection()?.isCollapsed === false;
			if (selecting || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey)
				event.stopPropagation();
		},
		{ capture: true },
	);
