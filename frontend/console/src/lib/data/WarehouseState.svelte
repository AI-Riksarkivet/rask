<script lang="ts">
	// Stops a warehouse, or starts it again.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import { formInPanel } from '#lib/settings/open-forms.ts';
	import { writeFailed } from '#lib/write-failed.ts';
	import type { Warehouse } from './catalog';
	import { fetchWarehouseCounts, setWarehouseActive } from './remote/warehouses.api.ts';
	import { holdsInWords } from './WarehouseHolds.svelte';

	let {
		warehouse,
		rule,
	}: { warehouse: Warehouse; /** Who may, as `writeFailed` takes it. */ rule: string } = $props();

	const id = $derived(warehouse.id);
	const active = $derived(warehouse.status === 'active');
	const countsRead = $derived(fetchWarehouseCounts({ warehouse: id }));
	const counts = $derived(countsRead.current);
	const holds = $derived(counts?.ok ? holdsInWords(counts.data) : null);

	let busy = $state(false);
	let problem = $state<string | null>(null);
	let stopping = $state<true | null>(null);
	formInPanel({ typed: () => false, busy: () => busy });

	async function set(next: boolean): Promise<void> {
		if (busy) return;
		busy = true;
		problem = null;
		const verb = next ? 'activate' : 'deactivate';
		try {
			const res = await setWarehouseActive({ id, active: next });
			if (!res.ok)
				problem = writeFailed(
					// The catalog answers a refused change 404, so that it does not tell whether the warehouse exists.
					res.status === 404 ? { ...res, status: 403 } : res,
					{ act: `${verb} this warehouse`, maybe: `it may have been ${verb}d`, rule },
				);
		} finally {
			busy = false;
		}
	}
</script>

<section class="flex flex-col items-start gap-3 text-sm">
	<p class="text-muted-foreground m-0">
		{#if active}
			The warehouse is active: what is in it can be read and written by whoever has access.
		{:else}
			The warehouse is deactivated: the catalog refuses every read and write of what is in it. Its
			data and its grants stay.
		{/if}
	</p>
	<Button
		variant="secondary"
		size="sm"
		disabled={busy}
		onclick={() => {
			if (active) stopping = true;
			else void set(true);
		}}>{active ? 'Deactivate' : 'Activate'}</Button
	>
	{#if problem}
		<Alert.Root live="assertive" variant="destructive" size="sm"
			><Alert.Title>{problem}</Alert.Title></Alert.Root
		>
	{/if}
</section>

<ConfirmWrite
	bind:about={stopping}
	title={() => `Deactivate warehouse ${id}?`}
	actionLabel={() => 'Deactivate'}
	{busy}
	onconfirm={() => set(false)}
>
	Until someone activates it again, the catalog refuses every read and write of what is in it{holds
		? ` (${holds})`
		: ''}. A storage credential it has given out works until it expires. Its data and its grants
	stay.
</ConfirmWrite>
