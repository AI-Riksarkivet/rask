<script lang="ts">
	// One principal: its name where the reader may see it, else its key, and a control that copies the key.
	import type { ClassValue } from 'svelte/elements';
	import { CopyButton } from '@ui-kit/core/copy-button';
	import { principalKey } from '../principal.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';

	let {
		value,
		fallback = 'system',
		truncate = false,
		class: className = undefined,
	}: {
		/** A principal key, a stored `user:<id>` or a userset; `null` for an action nobody is named for. */
		value: string | null | undefined;
		/** Shown when there is no subject. */
		fallback?: string;
		/** Keep to one line, cut with an ellipsis; the title holds the whole. */
		truncate?: boolean;
		class?: ClassValue;
	} = $props();

	const key = $derived(value ? principalKey(value) : null);
	const label = $derived(key === null ? null : principalLabel(key));
	const shown = $derived(label?.text ?? fallback);
	const named = $derived(key !== null && shown !== key);
	const title = $derived(label?.title ?? (truncate ? shown : undefined));
</script>

<span
	data-slot="subject"
	data-key={key}
	class={[
		'inline-flex max-w-full min-w-0 items-center gap-0.5 align-middle',
		{ truncate },
		className,
	]}
>
	<span
		data-slot="subject-id"
		class={[
			named ? 'select-text' : 'font-mono select-all',
			truncate ? 'min-w-0 truncate' : '[overflow-wrap:anywhere]',
		]}
		{title}>{shown}</span
	>
	{#if key}
		<CopyButton value={key} label={key} class="nodrag" />
	{/if}
</span>
