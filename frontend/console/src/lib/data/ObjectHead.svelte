<script lang="ts">
	// The head of a table's or namespace's page: its path (`acme › bronze › orders`) with the `$` id to copy beneath it,
	// its state beside the path, and what can be done at the right.
	import type { Snippet } from 'svelte';
	import { CopyButton } from '@ui-kit/core/copy-button';
	import { DELIMITER } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { KIND_ICONS } from '#lib/kind-icons.ts';

	let {
		id,
		kind,
		beside = undefined,
		actions = undefined,
	}: {
		id: string;
		kind: 'table' | 'namespace';
		beside?: Snippet;
		actions?: Snippet;
	} = $props();

	const Icon = $derived(KIND_ICONS[kind]);
</script>

<div class="text-muted-foreground flex flex-wrap items-start gap-2">
	<Icon class="mt-1 size-4 shrink-0" aria-hidden="true" />
	<div class="flex min-w-0 flex-col gap-0.5">
		<h1 class="text-foreground text-lg break-words">{catalogPath(id)}</h1>
		{#if id.includes(DELIMITER)}
			<span class="inline-flex items-center gap-1 font-mono text-sm">
				<span class="select-all break-all" data-testid="catalog-id">{id}</span>
				<CopyButton value={id} label="{kind} id" />
			</span>
		{/if}
	</div>
	{#if beside}<div class="flex min-h-6 items-center text-sm">{@render beside()}</div>{/if}
	{#if actions}<div class="ml-auto flex items-center gap-2">{@render actions()}</div>{/if}
</div>
