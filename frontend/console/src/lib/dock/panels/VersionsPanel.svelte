<script lang="ts">
	// The versions of the table on the bench. The one chosen here is the one whose rows the Rows panel shows.
	import { partErrored } from '#lib/data/catalog.ts';
	import { branchesIn, tagsIn } from '#lib/data/table-parts.ts';
	import TableVersions from '#lib/data/TableVersions.svelte';
	import { benchHref } from '#lib/dock/bench.svelte.ts';
	import TablePanel from './TablePanel.svelte';
</script>

<TablePanel>
	{#snippet children(table, detail, reload)}
		<TableVersions
			{table}
			tags={tagsIn(detail)}
			branches={branchesIn(detail)}
			currentVersion={detail.describe.version ?? null}
			effectivePolicy={partErrored(detail.policy) ? null : (detail.policy?.effective ?? null)}
			onreload={reload}
			frame="panel"
			hrefOf={benchHref}
		/>
	{/snippet}
</TablePanel>
