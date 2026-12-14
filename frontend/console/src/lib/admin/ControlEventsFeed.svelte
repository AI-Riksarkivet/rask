<script lang="ts">
	import { controlFeed } from '#lib/live/feeds.api.ts';
	import {
		grantDetail,
		objectLabel,
		type ControlEvent,
		type FeedEntry,
	} from '#lib/admin/control.ts';
	import { principalKey } from '#lib/access/principal.ts';
	import { Activity, ShieldAlert } from '@lucide/svelte';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Input } from '@riksarkivet/ui/input';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { Select } from '@riksarkivet/ui/select';
	import ControlEventLine from './ControlEventLine.svelte';

	// The page's one control feed (`feeds.api.ts`): the same poller every surface that re-reads on a
	// governance change holds, so this page adds no second request. It keeps the cursor, the window
	// and event_id dedup, and yields each failed poll: this page says what went wrong (the catalog's
	// status and detail), above the window it already has.
	const feed = controlFeed();

	// #70 — filter the RENDERED window, client-side. The live cursor's generator owns the
	// cursor and the window; filtering must never re-query per keystroke or the tail dies with the
	// eviction rule. So the filter is a pure function over the already-streamed array: typing narrows
	// what is shown, while the stream keeps appending underneath — clearing the filter shows
	// everything that arrived meanwhile.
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
		return [e.action, objectLabel(e), e.object_id, shownActor, shownSubject]
			.filter((f) => f !== '')
			.some((f) => f.toLowerCase().includes(needle));
	}

	// The type dropdown offers what the WINDOW actually contains — no hardcoded list to drift.
	const typesIn = (entries: readonly FeedEntry[]): string[] =>
		[...new Set(entries.flatMap((e) => (e.kind === 'event' ? [e.event.object_type] : [])))].sort();

	/** What a failed poll says: the status, and the catalog's own detail. */
	const failureText = (f: { status: number; detail: string }): string =>
		f.status === 0
			? `the catalog could not be reached (${f.detail})`
			: `HTTP ${f.status}: ${f.detail}`;
</script>

<section class="flex w-full flex-col gap-3 px-6 py-6">
	<header class="flex items-baseline gap-2.5">
		<Activity size={16} aria-hidden="true" />
		<h1 class="text-xl">Events</h1>
		<span class="text-muted-foreground text-[0.8125rem]">
			Governance changes across the estate, live
		</span>
	</header>

	{#if feed.current?.failure}
		<!-- Above the window, which stays as it was: a failed poll is news about the feed, not about
		     the changes already shown. -->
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
			<!-- The catalog keeps this feed in memory, per replica (`GET /management/v1/events`): a restart
			     empties it, so an empty feed says what it holds rather than that nothing changed. -->
			<Empty.Root size="sm" align="start">
				<Empty.Title>
					No changes since this catalog started. The feed holds only the governance changes the
					catalog has seen since its last start; earlier ones are in the audit trail.
				</Empty.Title>
			</Empty.Root>
		{:else}
			<div class="flex items-center gap-2">
				<Input
					class="max-w-85 flex-1 font-mono"
					type="search"
					placeholder="filter by action, object, subject or actor…"
					aria-label="Filter events"
					bind:value={q}
				/>
				<Select
					bind:value={typeFilter}
					ariaLabel="Filter by object type"
					options={[
						{ value: '', label: 'all types' },
						...typesIn(events).map((t) => ({ value: t, label: t })),
					]}
				/>
				{#if q || typeFilter}
					<span class="text-muted-foreground text-[0.8125rem]"
						>{shown.length} of {events.length}</span
					>
				{/if}
			</div>
			{#if shown.length === 0}
				<Empty.Root size="sm" align="start">
					<Empty.Title>
						Nothing in the window matches — the feed is still live underneath.
					</Empty.Title>
				</Empty.Root>
			{:else}
				<ul class="m-0 list-none p-0">
					{#each shown as entry (entry.key)}
						{#if entry.kind === 'event'}
							<ControlEventLine event={entry.event} />
						{:else}
							<li
								class="text-muted-foreground py-1.5 text-[0.8125rem]"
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
