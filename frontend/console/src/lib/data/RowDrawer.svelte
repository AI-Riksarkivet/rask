<script lang="ts">
	// The side panel a list opens for one row. The sheet's own close button is off, because two controls would be
	// named Close.
	import { buttonVariants } from '@ui-kit/core/button';
	import * as Sheet from '@ui-kit/core/sheet';
	import type { Snippet } from 'svelte';

	let {
		open = $bindable(false),
		title,
		description,
		children,
	}: {
		open?: boolean;
		title: string;
		description: string;
		children: Snippet;
	} = $props();
</script>

<Sheet.Root bind:open>
	<Sheet.Content side="right" showCloseButton={false}>
		<Sheet.Header>
			<Sheet.Title class="font-mono text-base break-all">{title}</Sheet.Title>
			<Sheet.Description>{description}</Sheet.Description>
		</Sheet.Header>
		<div class="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-4">
			{@render children()}
		</div>
		<Sheet.Footer class="flex-row justify-end">
			<Sheet.Close class={buttonVariants({ variant: 'secondary', size: 'sm' })}>Close</Sheet.Close>
		</Sheet.Footer>
	</Sheet.Content>
</Sheet.Root>
