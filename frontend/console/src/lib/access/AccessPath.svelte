<script lang="ts">
	// The way from a person to an object, one step after the other.
	import ObjectChip from '#lib/ObjectChip.svelte';
	import type { Step } from './way-words.ts';

	let { steps }: { steps: readonly Step[] } = $props();
</script>

<ol class="m-0 flex list-none flex-wrap items-center gap-y-3 p-0" data-testid="access-path">
	{#each steps as step, i (`${step.kind}:${step.title}`)}
		<li class="flex max-w-full min-w-0 items-center">
			{#if step.by}
				<span
					class="text-muted-foreground flex shrink-0 flex-col items-center gap-1 px-1.5 text-xs leading-none whitespace-nowrap"
				>
					{step.by}
					<svg width="34" height="7" viewBox="0 0 34 7" aria-hidden="true">
						<path d="M0 3.5h32M28 .7l4 2.8-4 2.8" fill="none" stroke="currentColor" />
					</svg>
				</span>
			{/if}
			<ObjectChip
				kind={step.kind}
				name={step.name}
				title={step.title}
				strong={i === 0 || i === steps.length - 1}
			/>
		</li>
	{/each}
</ol>
