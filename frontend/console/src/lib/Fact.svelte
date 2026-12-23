<script lang="ts">
	// One fact about an object, under its name, in a `dl`.
	import type { Snippet } from 'svelte';

	let {
		name,
		code = false,
		children,
	}: {
		name: string;
		/** The fact is something to copy, such as an address. */
		code?: boolean;
		children: Snippet;
	} = $props();
</script>

<div class="flex min-w-0 flex-col">
	<dt class="text-muted-foreground">{name}</dt>
	<dd class={code ? 'font-mono [overflow-wrap:anywhere]' : 'tabular-nums'}>{@render children()}</dd>
</div>
