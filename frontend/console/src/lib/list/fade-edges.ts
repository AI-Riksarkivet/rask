import type { Attachment } from 'svelte/attachments';

/** The longest fade, in px. It grows from nothing as the content is scrolled. */
const FADE = 32;

/** Fades the edge past which a table inside the element goes on, where it is wider than its place. */
export const fadeEdges: Attachment<HTMLElement> = (element) => {
	const box = element.querySelector<HTMLElement>('[data-slot="table-container"]');
	if (box === null) return;
	const draw = (): void => {
		const left = Math.min(FADE, box.scrollLeft);
		const right = Math.min(FADE, Math.max(0, box.scrollWidth - box.clientWidth - box.scrollLeft));
		box.style.maskImage =
			left + right < 1
				? ''
				: `linear-gradient(to right, transparent, #000 ${left}px, #000 calc(100% - ${right}px), transparent)`;
	};
	const observer = new ResizeObserver(draw);
	observer.observe(box);
	for (const child of box.children) observer.observe(child);
	box.addEventListener('scroll', draw, { passive: true });
	return () => {
		observer.disconnect();
		box.removeEventListener('scroll', draw);
	};
};
