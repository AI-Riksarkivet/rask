<script lang="ts">
	/** An object's labels as chips, `name` or `name=value`. */
	import { Badge } from '@ui-kit/core/badge';
	import { labelChips, type Labels } from './labels.ts';

	let { labels }: { labels: Labels } = $props();

	const chips = $derived(labelChips(labels));
</script>

{#if chips.length === 0}
	<span class="text-muted-foreground font-mono">—</span>
{:else}
	<span class="inline-flex flex-wrap gap-1" data-slot="label-chips">
		{#each chips as chip (chip)}
			<Badge variant="outline" class="font-mono tracking-normal normal-case">{chip}</Badge>
		{/each}
	</span>
{/if}
