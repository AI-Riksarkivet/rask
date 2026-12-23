<script lang="ts">
	// The design system's confirm by a typed name, which stays open while its write is out.
	import type { ComponentProps } from 'svelte';
	import { ConfirmByName } from '@ui-kit/core/confirm-by-name';
	import { unlessBusy } from './unless-busy.ts';

	let {
		open = $bindable(false),
		onOpenChange,
		busy = false,
		...rest
	}: ComponentProps<typeof ConfirmByName> = $props();

	function setOpen(next: boolean): void {
		open = next;
		onOpenChange?.(next);
	}
</script>

<ConfirmByName {...rest} {busy} bind:open={() => open, unlessBusy(() => busy, setOpen)} />
