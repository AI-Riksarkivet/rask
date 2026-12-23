<script lang="ts">
	// A table row about someone that opens to why. The row takes the click, and the button in it is what a keyboard and a
	// screen reader reach, whose click arrives here too.
	import type { Snippet } from 'svelte';
	import { ChevronRight } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import * as Table from '@ui-kit/core/table';

	let {
		key,
		label,
		columns,
		opened,
		ontoggle,
		children,
		why,
	}: {
		/** The principal key the row is about. */
		key: string;
		label: string;
		/** How many cells the row has, the button's included. */
		columns: number;
		opened: boolean;
		ontoggle: () => void;
		/** The row's cells, without the button's. */
		children: Snippet;
		why: Snippet;
	} = $props();
</script>

<Table.Row class="cursor-pointer" data-key={key} onclick={ontoggle}>
	{@render children()}
	<Table.Cell class="text-right">
		<Button variant="ghost" size="icon-xs" aria-expanded={opened} aria-label={label}>
			<ChevronRight class={['transition-transform', { 'rotate-90': opened }]} aria-hidden="true" />
		</Button>
	</Table.Cell>
</Table.Row>
{#if opened}
	<Table.Row class="hover:bg-transparent" data-testid="access-why">
		<Table.Cell colspan={columns} class="bg-background px-2.5 py-4 whitespace-normal">
			<div class="flex flex-col gap-5">{@render why()}</div>
		</Table.Cell>
	</Table.Row>
{/if}
