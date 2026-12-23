<script lang="ts">
	// The rows of the table on the bench, as they were in the version chosen in the Versions panel.
	import { Button } from '@ui-kit/core/button';
	import { page } from '$app/state';
	import { commitIn } from '#lib/data/provenance.ts';
	import type { SchemaField } from '#lib/data/table-detail/type-name.ts';
	import { tagsIn } from '#lib/data/table-parts.ts';
	import TablePreview from '#lib/data/TablePreview.svelte';
	import { showNewest } from '#lib/dock/bench.svelte.ts';
	import TablePanel from './TablePanel.svelte';

	const chosen = $derived(commitIn(page.url.searchParams));
</script>

<TablePanel>
	{#snippet children(table, detail)}
		{#if chosen !== null}
			<p class="mb-3 flex flex-wrap items-center gap-x-2 text-sm" data-testid="rows-version">
				Version {chosen.version}{chosen.branch
					? ` on the branch ${chosen.branch}`
					: detail.describe.version == null
						? ''
						: ` of ${detail.describe.version}`}.
				<Button variant="link" size="sm" class="h-auto p-0" onclick={showNewest}
					>Show the newest</Button
				>
			</p>
		{/if}
		<TablePreview
			{table}
			latest={detail.describe.version ?? null}
			tags={tagsIn(detail)}
			fields={(detail.describe.schema?.fields ?? []) as SchemaField[]}
			frame="panel"
		/>
	{/snippet}
</TablePanel>
