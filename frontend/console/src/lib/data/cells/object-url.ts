import type { Attachment } from 'svelte/attachments';

/** Shows a file in a picture, a sound or a film element. The browser keeps the bytes behind an object URL until it is
 *  revoked, which here is when the element goes. */
export const showing =
	(blob: Blob): Attachment<HTMLImageElement | HTMLMediaElement> =>
	(element) => {
		const url = URL.createObjectURL(blob);
		element.src = url;
		return () => {
			URL.revokeObjectURL(url);
		};
	};

/** Long enough for the browser to have opened the address. */
const SAVE_MS = 10_000;

/** Saves a file under `name`, as a download would. */
export function save(blob: Blob, name: string): void {
	const url = URL.createObjectURL(blob);
	const link = document.createElement('a');
	link.href = url;
	link.download = name;
	link.click();
	setTimeout(() => {
		URL.revokeObjectURL(url);
	}, SAVE_MS);
}
