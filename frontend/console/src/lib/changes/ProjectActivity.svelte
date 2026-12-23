<script lang="ts">
	// A project's writes and its governance changes as one list.
	import { Button } from '@ui-kit/core/button';
	import { Spinner } from '@ui-kit/core/spinner';
	import NothingHere from '#lib/NothingHere.svelte';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import ChangeList from './ChangeList.svelte';
	import { ProjectChanges } from './project-changes.svelte.ts';

	let { project, warehouses }: { project: string; warehouses: readonly string[] } = $props();

	// svelte-ignore state_referenced_locally (the page makes this component anew for each project)
	const read = new ProjectChanges(project, () => warehouses);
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
{:else}
	<ChangeList changes={read.changes} {project} kinds={read.admin} border={read.border}>
		{#snippet notes()}
			{#if !read.admin || !read.complete || read.hasOlder}
				<div class="text-muted-foreground flex flex-col gap-1 text-sm">
					{#if !read.admin}
						<p class="m-0">
							These are the writes. Only an estate admin sees the governance changes, such as who
							was given access.
						</p>
					{/if}
					{#if !read.complete}
						<p class="m-0">Some writes are left out, because you may not see their tables.</p>
					{/if}
					{#if read.hasOlder}
						<p class="m-0">
							Some writes are not read yet. “Show older writes” at the end of the list reads more.
						</p>
					{/if}
				</div>
			{/if}
		{/snippet}
		{#if read.changes.length === 0 && !failure && !read.hasOlder}
			<NothingHere>
				{read.admin
					? 'No write to this project’s tables is recorded, and none of the governance changes the catalog still keeps is about it.'
					: 'No write to this project’s tables is recorded.'}
			</NothingHere>
		{/if}
		{#if read.hasOlder || read.readingOlder}
			<Button
				variant="secondary"
				class="self-start"
				disabled={read.readingOlder}
				onclick={read.showOlder}>{read.readingOlder ? 'Reading…' : 'Show older writes'}</Button
			>
		{/if}
	</ChangeList>
{/if}
