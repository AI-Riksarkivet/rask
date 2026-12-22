<script lang="ts">
	/** An object's labels as chips, `name` or `name=value`, each of which says who set it and when. */
	import LabelChip from './LabelChip.svelte';
	import type { Attachments, Labels } from './labels.ts';

	let { labels, attachments }: { labels: Labels; attachments: Attachments } = $props();

	const names = $derived(Object.keys(labels).sort());
</script>

{#if names.length === 0}
	<span class="text-muted-foreground font-mono">—</span>
{:else}
	<span class="inline-flex flex-wrap gap-1" data-slot="label-chips">
		{#each names as name (name)}
			<LabelChip {name} value={labels[name] ?? null} attachment={attachments[name]} />
		{/each}
	</span>
{/if}
