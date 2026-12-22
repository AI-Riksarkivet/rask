import * as v from 'valibot';

const KEY = 'rask-console-side-pane';

export const DEFAULT_WIDTH = 280;
export const LEAST_WIDTH = 200;
const MOST_WIDTH = 560;
/** The room that the page beside the column keeps. */
const PAGE_LEAST = 480;

const Kept = v.object({ open: v.boolean(), width: v.number() });

function kept(): v.InferOutput<typeof Kept> {
	try {
		const read = v.safeParse(Kept, JSON.parse(localStorage.getItem(KEY) ?? 'null'));
		if (read.success) return read.output;
	} catch {
		// Storage is refused, or holds something else.
	}
	return { open: true, width: DEFAULT_WIDTH };
}

/** The widest the column may be in `room` pixels, which it shares with the page. `0` is a room not measured yet. */
export function mostWidth(room: number): number {
	return room === 0 ? MOST_WIDTH : Math.max(LEAST_WIDTH, Math.min(MOST_WIDTH, room - PAGE_LEAST));
}

/** The column beside the page, as the reader last left it in this browser. */
export class SidePaneState {
	readonly #start = kept();
	open = $state(this.#start.open);
	/** As the reader set it, in pixels. In a small window the column is drawn narrower. */
	width = $state(this.#start.width);

	toggle(): void {
		this.open = !this.open;
		this.#keep();
	}

	resizeTo(width: number): void {
		this.width = width;
		this.#keep();
	}

	/** Where storage is refused, the column is as the reader left it until the page is closed. */
	#keep(): void {
		try {
			localStorage.setItem(KEY, JSON.stringify({ open: this.open, width: this.width }));
		} catch {
			// Storage is refused.
		}
	}
}
