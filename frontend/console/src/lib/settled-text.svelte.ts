import { onDestroy } from 'svelte';

/** How long a person must stop typing before a search is sent. */
const PAUSE_MS = 200;

/** Text being typed, and what it was once the typing paused, which is what a search asks the catalog for. Make it
 *  while a component starts. */
export class SettledText {
	typed = $state('');
	/** Without the spaces around it. */
	settled = $state('');
	/** Whether `settled` is what stands in the field. */
	readonly current = $derived(this.settled === this.typed.trim());
	#timer: ReturnType<typeof setTimeout> | undefined;
	readonly #pause: number;

	constructor(pause = PAUSE_MS) {
		this.#pause = pause;
		onDestroy(() => clearTimeout(this.#timer));
	}

	type(next: string): void {
		this.typed = next;
		clearTimeout(this.#timer);
		this.#timer = setTimeout(() => (this.settled = next.trim()), this.#pause);
	}

	clear(): void {
		clearTimeout(this.#timer);
		this.typed = '';
		this.settled = '';
	}
}
