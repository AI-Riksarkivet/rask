<script lang="ts">
	// One line that opens to what stands behind it. What is behind it is made when it opens, so it may read then.
	import type { Snippet } from 'svelte';
	import { ChevronRight } from '@lucide/svelte';
	import * as Collapsible from '@ui-kit/core/collapsible';

	let { label, children }: { label: string; children: Snippet } = $props();

	let open = $state(false);
</script>

<Collapsible.Root bind:open>
	<Collapsible.Trigger
		class="group text-muted-foreground hover:text-foreground focus-visible:outline-ring inline-flex cursor-pointer items-center gap-1 text-left focus-visible:outline-2 focus-visible:outline-offset-2"
	>
		<ChevronRight
			size={14}
			class="transition-transform group-data-[state=open]:rotate-90"
			aria-hidden="true"
		/>
		{label}
	</Collapsible.Trigger>
	<Collapsible.Content>
		{#if open}{@render children()}{/if}
	</Collapsible.Content>
</Collapsible.Root>
