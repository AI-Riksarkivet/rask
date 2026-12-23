<script lang="ts">
	// What a drop does with something in the warehouse that `id` opens with.
	import { warehouseOf } from '#lib/api/identifiers.ts';
	import KeptFor from './KeptFor.svelte';
	import { fetchWarehouse } from './remote/warehouses.api.ts';

	let { id }: { id: string } = $props();

	// The read and its answer are separate deriveds, because a derived does not track the state of a read that it
	// created itself.
	const read = $derived(fetchWarehouse(warehouseOf(id)));
	const answer = $derived(read.current);
	const days = $derived(
		answer?.ok ? (answer.data.effective_delete_profile.grace_days ?? 0) : undefined,
	);
</script>

<!-- The estate's own warehouse has no record, so its read fails. -->
<KeptFor {days} failed={read.error !== undefined || answer?.ok === false} />
