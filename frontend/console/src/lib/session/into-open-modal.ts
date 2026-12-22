// Puts a copy of the session-ended notice inside the topmost open modal. A modal keeps the keyboard inside it, so
// without the copy "Sign in again" could be reached only by closing the modal and losing what was typed there.
import { mount, unmount } from 'svelte';
import type { Attachment } from 'svelte/attachments';
import SessionEndedNotice from './SessionEndedNotice.svelte';

// `aria-modal` leaves out a popover with the role `dialog`, which does not keep the keyboard.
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
