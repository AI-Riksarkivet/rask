<script lang="ts">
	// The head of a page: its icon and name, its state beside the name, what can be done at the right, and one line on
	// what the page is for.
	import type { Component, Snippet } from 'svelte';
	import type { ClassValue } from 'svelte/elements';

	let {
		icon: Icon,
		name,
		beside = undefined,
		actions = undefined,
		children = undefined,
		class: className = undefined,
	}: {
		icon: Component<{ class?: string; 'aria-hidden'?: 'true' }>;
		name: string;
		beside?: Snippet;
		actions?: Snippet;
		/** What the page is for. */
		children?: Snippet;
		class?: ClassValue;
	} = $props();
</script>

<header class={['flex flex-col gap-1.5', className]}>
	<div class="flex min-h-8 flex-wrap items-center gap-2">
		<Icon class="text-muted-foreground size-4 shrink-0" aria-hidden="true" />
		<h1 class="min-w-0 text-xl [overflow-wrap:anywhere]">{name}</h1>
		{@render beside?.()}
		{#if actions}<div class="ml-auto flex items-center gap-2">{@render actions()}</div>{/if}
	</div>
	{#if children}
		<p class="text-muted-foreground m-0 max-w-[78ch] text-sm">{@render children()}</p>
	{/if}
</header>
