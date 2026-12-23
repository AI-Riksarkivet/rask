<script lang="ts">
	// Picks what is asked about: an action or a level that the authorization model defines on a kind of object.
	import PickField from '#lib/PickField.svelte';
	import { askable, askedWords } from './asked-words.ts';

	let {
		value = $bindable(''),
		label,
		dsl,
		kind,
		id,
	}: {
		/** The relation as the model names it. */
		value?: string;
		label: string;
		/** The model's text; `null` until it is read. */
		dsl: string | null;
		kind: string;
		/** The field's id, by which a visible label names it. */
		id?: string;
	} = $props();

	let typed = $state('');
	const groups = $derived(dsl === null ? [] : askable(dsl, kind, typed));
</script>

<PickField
	{id}
	bind:value
	bind:typed
	{label}
	shown={askedWords(value)}
	{groups}
	noun={{ one: 'action', other: 'actions' }}
	placeholder="Pick an action"
	searchPlaceholder="read, drop, can_create_branch"
	empty="The authorization model names nothing on this kind of object."
	loading={dsl === null}
/>
