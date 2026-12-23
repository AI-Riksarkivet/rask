<script lang="ts">
	// The estate's governance changes, live.
	import { Spinner } from '@ui-kit/core/spinner';
	import Fold from '#lib/Fold.svelte';
	import { controlFeed } from '#lib/live/feeds.api.ts';
	import NothingHere from '#lib/NothingHere.svelte';
	import { plural } from '#lib/plural.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import ChangeList from './ChangeList.svelte';
	import { changeOf } from './change.ts';
	import { settled } from './list.ts';

	const feed = controlFeed();
	const entries = $derived(feed.current?.entries ?? []);
	const failure = $derived(feed.current?.failure ?? null);
	const changes = $derived(
		settled(entries.flatMap((entry) => (entry.kind === 'event' ? [changeOf(entry.event)] : []))),
	);
	const unreadable = $derived(
		entries.flatMap((entry) => (entry.kind === 'unreadable' ? [entry] : [])),
	);
</script>

{#if failure}
	<ReadFailed what="The newest changes" {failure} />
{/if}
{#if feed.current === undefined}
	<Spinner label="Reading what happened…" showLabel />
{:else}
	<ChangeList {changes}>
		{#snippet notes()}
			{#if unreadable.length > 0}
				<div class="text-sm" data-testid="unreadable-events">
					<Fold
						label="{plural(unreadable.length, 'event')} could not be read, and {unreadable.length ===
						1
							? 'is'
							: 'are'} not in this list"
					>
						<ul class="text-muted-foreground m-0 list-none py-1 pl-5">
							{#each unreadable as { key, reason } (key)}
								<li class="py-0.5 [overflow-wrap:anywhere]">One {reason}.</li>
							{/each}
						</ul>
					</Fold>
				</div>
			{/if}
		{/snippet}
		{#if changes.length === 0 && !failure}
			<NothingHere>
				No change to show. The catalog keeps a change for a limited time, which the estate’s
				operator sets, and it keeps none where it publishes no events.
			</NothingHere>
		{/if}
	</ChangeList>
{/if}
