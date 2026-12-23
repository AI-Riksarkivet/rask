<script lang="ts">
	// For how long something can be restored once it is dropped or deleted, or that it cannot.
	import Moment from '#lib/Moment.svelte';
	import { daysInWords } from './trash.ts';

	let {
		days,
		failed,
	}: {
		/** 0 where nothing is kept, and `undefined` until it is read. */
		days: number | undefined;
		/** Set where it could not be read. */
		failed: boolean;
	} = $props();

	const DAY_MS = 86_400_000;
</script>

{#if failed}
	The catalog does not say whether it can be restored afterwards.
{:else if days === undefined}
	Reading for how long it can be restored…
{:else if days > 0}
	It can be restored for {daysInWords(days)}, until <Moment
		at={new Date(Date.now() + days * DAY_MS).toISOString()}
	/>. After that its data is deleted.
{:else}
	It cannot be restored afterwards: its data is deleted at once.
{/if}
