<script lang="ts">
	// Shown where the catalog does not know a table: the drop that took it, when the trash still holds it.
	//
	// Only a 404 or an empty list from the trash means that nothing can be restored. While the read is out, or after it
	// failed, this must not say that the data is gone.
	import type { Snippet } from 'svelte';
	import { Spinner } from '@ui-kit/core/spinner';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import Dropped from '../Dropped.svelte';
	import { fetchTableTasks, type TrashEntry } from '../remote/catalog.api';
	import { newestDrop } from '../trash';

	let {
		table,
		onrestored,
		absent,
	}: {
		table: string;
		onrestored: () => Promise<unknown>;
		/** Shown when the trash holds no table of this name that the reader may see. */
		absent: Snippet;
	} = $props();

	const tasks = $derived(fetchTableTasks(table));
	// The read first shows the answer kept from an earlier visit, whose record may since be restored or expired. Only
	// this visit's own answer is used.
	const visit = $derived(tasks.visit());
	const answer = $derived.by(
		():
			| { state: 'loading' }
			| { state: 'done'; entry: TrashEntry | null }
			| { state: 'failed'; failure: { status: number; detail?: string } } => {
			if (!visit.settled) return { state: 'loading' };
			const res = visit.current;
			if (res?.ok) return { state: 'done', entry: newestDrop(res.data) ?? null };
			if (res?.status === 404) return { state: 'done', entry: null };
			return { state: 'failed', failure: res ?? { status: 502 } };
		},
	);
	const dropped = $derived(answer.state === 'done' ? answer.entry : null);
</script>

{#if answer.state === 'loading'}
	<Spinner label="Looking for this table in the trash…" showLabel />
{:else if answer.state === 'failed'}
	<ReadFailed
		what="The catalog does not know this table. Whether its trash holds it"
		failure={answer.failure}
		onretry={() => void tasks.refresh()}
	/>
{:else if dropped}
	{#key dropped.uuid}
		<Dropped entry={dropped} {onrestored} />
	{/key}
{:else}
	{@render absent()}
{/if}
