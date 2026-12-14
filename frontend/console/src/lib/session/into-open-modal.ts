// While a modal is open its focus scope keeps the keyboard inside it, and the page under it cannot be reached by Tab.
// So the session-ended notice is also mounted inside the topmost open modal, first in its flow, where a keyboard
// reaches "Sign in again" without the modal closing and its draft going with it. The floating notice announces the
// ending; the copy is only reached, so it is said once. It follows the modals as they open
// and close, and leaves none behind.
import { mount, unmount } from 'svelte';
import type { Attachment } from 'svelte/attachments';
import SessionEndedNotice from './SessionEndedNotice.svelte';

// A modal only: a popover that names itself a dialog (the bell) keeps no focus scope over the page, so the floating
// notice is reachable from it and a copy inside it would be a second one.
const OPEN_MODAL =
	'[role="dialog"][aria-modal="true"][data-state="open"], [role="alertdialog"][aria-modal="true"][data-state="open"]';

export function intoOpenModal(onsignin: () => void): Attachment<HTMLElement> {
	return () => {
		let host: Element | null = null;
		let copy: ReturnType<typeof mount> | null = null;
		const place = (): void => {
			const modal = [...document.querySelectorAll(OPEN_MODAL)].at(-1) ?? null;
			if (modal === host) return;
			if (copy) void unmount(copy);
			copy = null;
			host = modal;
			if (modal)
				copy = mount(SessionEndedNotice, {
					target: modal,
					anchor: modal.firstChild ?? undefined,
					props: { onsignin, announced: false },
				});
		};
		place();
		const watch = new MutationObserver(place);
		watch.observe(document.body, {
			subtree: true,
			childList: true,
			attributes: true,
			attributeFilter: ['data-state'],
		});
		return () => {
			watch.disconnect();
			if (copy) void unmount(copy);
		};
	};
}
