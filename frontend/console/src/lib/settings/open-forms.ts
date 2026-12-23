import { getContext, onDestroy, setContext } from 'svelte';

const KEY = Symbol('open forms');

type Form = {
	/** Whether closing the panel would lose something that was typed. */
	typed: () => boolean;
	/** Whether its write is out. */
	busy: () => boolean;
};

/** Called by a panel: the forms that are open in it. */
export function openForms(): Form {
	const forms = setContext(KEY, new Set<Form>());
	return {
		typed: () => [...forms].some((form) => form.typed()),
		busy: () => [...forms].some((form) => form.busy()),
	};
}

/** Called by a form while it starts, so that the panel it is in asks before it closes on what was typed. A form outside a
 *  panel may call it too. */
export function formInPanel(form: Form): void {
	const forms = getContext<Set<Form> | undefined>(KEY);
	if (forms === undefined) return;
	forms.add(form);
	onDestroy(() => forms.delete(form));
}
