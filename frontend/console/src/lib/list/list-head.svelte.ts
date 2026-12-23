import { getContext, setContext, type Snippet } from 'svelte';

const KEY = Symbol('list head');

/** The place at the right of the head that several lists share. */
class ListHead {
	actions = $state.raw<Snippet | null>(null);
}

export const listHead = (): ListHead => setContext(KEY, new ListHead());

/** Draws `actions` in the head of the page while the list that calls this is on it. */
export function headActions(actions: () => Snippet): void {
	const head = getContext<ListHead | undefined>(KEY);
	$effect(() => {
		if (head === undefined) return;
		const drawn = actions();
		head.actions = drawn;
		return () => {
			// The next list can have put its own there already.
			if (head.actions === drawn) head.actions = null;
		};
	});
}
