/**
 * The setter for a dialog's `bind:open` that leaves it open while its write is out. What the write answers is shown in the
 * dialog, and Escape or a click beside it would close it before.
 */
export const unlessBusy =
	(busy: () => boolean, set: (open: boolean) => void) =>
	(open: boolean): void => {
		if (open || !busy()) set(open);
	};
