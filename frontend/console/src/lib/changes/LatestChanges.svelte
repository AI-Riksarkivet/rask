<script lang="ts">
	// The newest lines of a project's Activity.
	import { Spinner } from '@ui-kit/core/spinner';
	import NothingHere from '#lib/NothingHere.svelte';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import ChangeLine from './ChangeLine.svelte';
	import { linesOf } from './list.ts';
	import { changeNames } from './names.svelte.ts';
	import { ProjectChanges } from './project-changes.svelte.ts';

	let { project, warehouses }: { project: string; warehouses: readonly string[] } = $props();

	const LINES = 5;

	// svelte-ignore state_referenced_locally (the page makes this component anew for each project)
	const read = new ProjectChanges(project, () => warehouses);
	const lines = $derived(linesOf(read.changes).slice(0, LINES));
	// svelte-ignore state_referenced_locally (as above)
	const names = changeNames(() => lines.flatMap((line) => line.changes), project);
	const failure = $derived(read.commitsFailure);
</script>

{#if failure && !failure.ok}
	<ReadFailed what="The writes" {failure} onretry={read.refresh} />
{/if}
{#if read.feedFailure}
	<ReadFailed what="The governance changes" failure={read.feedFailure} />
{/if}
{#if read.opening}
	<Spinner label="Reading what happened…" showLabel />
{:else if lines.length > 0}
	<ul class="m-0 list-none p-0" aria-label="Latest changes">
		{#each lines as line (line.changes.at(-1)?.key)}
			<ChangeLine {line} {names} />
		{/each}
	</ul>
{:else if !failure && !read.feedFailure}
	<NothingHere>Nothing is recorded yet.</NothingHere>
{/if}
