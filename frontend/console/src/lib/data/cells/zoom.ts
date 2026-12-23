// How a picture lies in the window that shows it. Adapted from Baby UI's `lightbox`
// (https://github.com/kanakkholwal/baby-ui, Apache-2.0).
export type Size = { w: number; h: number };
/** How much larger than fitted, and how far its middle lies from the stage's. */
export type View = { scale: number; x: number; y: number };

export const FIT: View = { scale: 1, x: 0, y: 0 };
const MAX_SCALE = 8;

/** The size of a picture that is whole on its stage. A small one is not enlarged. */
export function fitted(natural: Size, stage: Size): Size {
	if (natural.w <= 0 || natural.h <= 0) return { w: 0, h: 0 };
	const by = Math.min(1, stage.w / natural.w, stage.h / natural.h);
	return { w: natural.w * by, h: natural.h * by };
}

/** The view with its scale within bounds and no empty stage beside an enlarged picture. A large picture may grow until two
 *  pixels of the screen show one of its own. */
export function clamped(view: View, natural: Size, base: Size, stage: Size): View {
	const largest = Math.max(MAX_SCALE, base.w > 0 ? (2 * natural.w) / base.w : 0);
	const scale = Math.min(largest, Math.max(1, view.scale));
	const [x, y] = [
		Math.max(0, (base.w * scale - stage.w) / 2),
		Math.max(0, (base.h * scale - stage.h) / 2),
	];
	return {
		scale,
		x: Math.min(x, Math.max(-x, view.x)),
		y: Math.min(y, Math.max(-y, view.y)),
	};
}

/** The view enlarged by `factor` around a point of the stage, given from its middle, which stays where it is. */
export function zoomed(
	view: View,
	factor: number,
	point: { x: number; y: number },
	lie: { natural: Size; base: Size; stage: Size },
): View {
	const { scale } = clamped(
		{ ...view, scale: view.scale * factor },
		lie.natural,
		lie.base,
		lie.stage,
	);
	const by = scale / view.scale;
	return clamped(
		{ scale, x: point.x - (point.x - view.x) * by, y: point.y - (point.y - view.y) * by },
		lie.natural,
		lie.base,
		lie.stage,
	);
}
