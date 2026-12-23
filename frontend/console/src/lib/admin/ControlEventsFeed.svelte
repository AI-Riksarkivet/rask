<script lang="ts">
	import { controlFeed } from '#lib/live/feeds.api.ts';
	import {
		changeInWords,
		grantDetail,
		objectLabel,
		type ControlEvent,
		type FeedEntry,
	} from '#lib/admin/control.ts';
	import { principalKey } from '#lib/access/principal.ts';
	import { ShieldAlert } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { SearchInput } from '@ui-kit/core/search-input';
	import { Spinner } from '@ui-kit/core/spinner';
	import { Select } from '@ui-kit/core/select';
	import ControlEventLine from './ControlEventLine.svelte';
	import NothingHere from '#lib/NothingHere.svelte';

	const feed = controlFeed();

	let q = $state('');
	let typeFilter = $state('');

	/** An unreadable entry has no fields to match, so it shows only while nothing filters. */
	function matches(entry: FeedEntry): boolean {
		if (entry.kind === 'unreadable') return !typeFilter && !q.trim();
		const e = entry.event;
		if (typeFilter && e.object_type !== typeFilter) return false;
		const needle = q.trim().toLowerCase();
		if (!needle) return true;
		const grant = grantDetail(e);
		const shownActor = e.actor === null ? 'system' : principalKey(e.actor);
		const shownSubject = grant === null ? '' : principalKey(grant.subject);
		const change = changeInWords(e);
		return [
			e.action,
			objectLabel(e),
			e.object_id,
			shownActor,
			shownSubject,
			change?.action ?? '',
			change?.detail ?? '',
		]
			.filter((f) => f !== '')
			.some((f) => f.toLowerCase().includes(needle));
	}

	const typesIn = (entries: readonly FeedEntry[]): string[] =>
		[...new Set(entries.flatMap((e) => (e.kind === 'event' ? [e.event.object_type] : [])))].sort();

	const failureText = (f: { status: number; detail: string }): string =>
		f.status === 0
			? `the catalog could not be reached (${f.detail})`
			: `HTTP ${f.status}: ${f.detail}`;
</script>

<section class="flex w-full flex-col gap-3" aria-labelledby="changes-heading">
	<h2 id="changes-heading" class="text-base">Governance changes, live</h2>

	{#if feed.current?.failure}
		<Alert.Root variant="destructive" data-testid="control-feed-failure">
			<ShieldAlert aria-hidden="true" />
			<Alert.Title>Feed unavailable: {failureText(feed.current.failure)}</Alert.Title>
		</Alert.Root>
	{/if}
	{#if feed.current === undefined}
		<Spinner label="Connecting to the live feed…" showLabel />
	{:else if !(feed.current.failure && feed.current.entries.length === 0)}
		{@const events = feed.current.entries}
		{@const shown = events.filter(matches)}

		{#if events.length === 0}
			<NothingHere>
				No governance changes to show. The feed keeps a change for a limited time, which the
				estate’s operator sets, and it stays empty where the catalog publishes no events.
			</NothingHere>
		{:else}
			<div class="flex items-center gap-2">
				<SearchInput
					class="w-85"
					label="Filter events"
					placeholder="Action, object, subject or actor…"
					bind:value={q}
				/>
				<Select
					bind:value={typeFilter}
					ariaLabel="Filter by object type"
					options={[
						{ value: '', label: 'All types' },
						...typesIn(events).map((t) => ({ value: t, label: t })),
					]}
				/>
				{#if q || typeFilter}
					<span class="text-muted-foreground text-sm">{shown.length} of {events.length}</span>
				{/if}
			</div>
			{#if shown.length === 0}
				<NothingHere>
					Nothing in the window matches — the feed is still live underneath.
				</NothingHere>
			{:else}
				<ul class="m-0 list-none p-0">
					{#each shown as entry (entry.key)}
						{#if entry.kind === 'event'}
							<ControlEventLine event={entry.event} />
						{:else}
							<li
								class="text-muted-foreground py-1.5 text-sm"
								data-testid="control-event-unreadable"
							>
								An event the console could not read: it {entry.reason}.
							</li>
						{/if}
					{/each}
				</ul>
			{/if}
		{/if}
	{/if}
</section>
