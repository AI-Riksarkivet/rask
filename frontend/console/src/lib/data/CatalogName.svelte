<script lang="ts">
	// The heading of a table's or namespace's page: its path (`acme › bronze › orders`), and beneath it the `$` id
	// to copy.
	import { CopyButton } from '@ui-kit/core/copy-button';
	import { DELIMITER } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';

	let { id, kind }: { id: string; kind: 'table' | 'namespace' } = $props();
</script>

<span class="flex min-w-0 flex-col gap-0.5" data-slot="catalog-name">
	<h1 class="text-foreground text-lg break-words">{catalogPath(id)}</h1>
	{#if id.includes(DELIMITER)}
		<span class="text-muted-foreground inline-flex items-center gap-1 font-mono text-sm">
			<span class="select-all break-all" data-testid="catalog-id">{id}</span>
			<CopyButton value={id} label="{kind} id" />
		</span>
	{/if}
</span>
