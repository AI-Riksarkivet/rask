<script lang="ts">
	// A panel about the table on the bench: what it draws from the table's aggregate, or why there is nothing to draw.
	import { BitsConfig } from 'bits-ui';
	import type { Snippet } from 'svelte';
	import { Spinner } from '@ui-kit/core/spinner';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import type { TableDetail } from '#lib/data/catalog.ts';
	import { fetchTableDetail } from '#lib/data/remote/catalog.api.ts';
	import { tableOnBench } from '#lib/dock/bench.svelte.ts';
	import NothingHere from '#lib/NothingHere.svelte';
	import ReadFailed from '#lib/ReadFailed.svelte';

	let {
		children,
	}: { children: Snippet<[table: string, detail: TableDetail, reload: () => Promise<void>]> } =
		$props();

	const table = $derived(tableOnBench());
	const read = $derived(table === null ? null : fetchTableDetail({ table }));
	const answer = $derived(read?.current);
	const hidden = $derived(answer?.ok === false && [403, 404].includes(answer.status));

	/** The body of the window that the panel is in: a menu drawn in another window's could not be seen here. */
	let body = $state<HTMLElement>();
	function ownBody(node: HTMLElement): void {
		body = node.ownerDocument.body;
	}
</script>

<div class="h-full p-4" {@attach ownBody}>
	{#if table === null}
		<NothingHere>Choose a table above.</NothingHere>
	{:else if answer === undefined}
		<Spinner label="Reading the table…" showLabel />
	{:else if hidden}
		<NothingHere>
			No table {catalogPath(table)} that you can see: it does not exist, or you hold no grant on it.
		</NothingHere>
	{:else if !answer.ok}
		<ReadFailed what="The table" failure={answer} onretry={() => void read?.refresh()} />
	{:else if answer.data.declared}
		<NothingHere>Nothing has been written to this table yet.</NothingHere>
	{:else if body}
		{@const detail = answer.data}
		<BitsConfig defaultPortalTo={body}>
			{#key table}
				{@render children(table, detail, async () => {
					await read?.refresh();
				})}
			{/key}
		</BitsConfig>
	{/if}
</div>
