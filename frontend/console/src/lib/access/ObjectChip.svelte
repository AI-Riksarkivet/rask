<script lang="ts">
	// A person, a role or an object of the catalog, as a path and a graph of grants draw it.
	import { Box } from '@lucide/svelte';
	import type { Component } from 'svelte';
	import type { ClassValue } from 'svelte/elements';
	import { capitalised } from '#lib/capitalised.ts';
	import { KIND_ICONS } from '#lib/kind-icons.ts';

	let {
		kind,
		name,
		note = null,
		title = null,
		strong = false,
		oneLine = false,
		class: className = undefined,
	}: {
		kind: string;
		name: string;
		/** Said beside the kind: what holds the object. */
		note?: string | null;
		/** The whole name, when `name` is only a part of it. */
		title?: string | null;
		/** Marks what the drawing is about. */
		strong?: boolean;
		/** Cuts a long name off, where the chip has a fixed height. */
		oneLine?: boolean;
		class?: ClassValue;
	} = $props();

	const icons: Readonly<Record<string, Component>> = KIND_ICONS;
	const Icon = $derived(icons[kind] ?? Box);
	const kindName = $derived.by(() => {
		const words = capitalised(kind === 'account' ? 'service account' : kind.replaceAll('_', ' '));
		return note === null ? words : `${words} ${note}`;
	});
</script>

<span
	class={[
		'flex min-w-0 items-center gap-2 rounded-lg border px-2.5 py-1.5',
		strong ? 'border-primary bg-primary/10' : 'border-border bg-card',
		className,
	]}
	{title}
	data-slot="object-chip"
>
	<Icon size={15} class="text-muted-foreground shrink-0" aria-hidden="true" />
	<span class="flex min-w-0 flex-col leading-tight">
		<span class={['text-muted-foreground text-xs leading-tight', { truncate: oneLine }]}>
			{kindName}
		</span>
		<span class={oneLine ? 'truncate' : '[overflow-wrap:anywhere] whitespace-normal'}>{name}</span>
	</span>
</span>
