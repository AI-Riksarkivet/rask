<script lang="ts">
	// #71 what just happened in a project: the 10 most recent control events on it and its warehouses,
	// newest first, with the estate-wide, filterable stream one link away. The feed is estate-admin
	// gated at the catalog, so the page reads it only for an estate admin and hands this section the
	// read (or none); anyone else sees a quiet denial, not an error.
	import { resolve } from '$app/paths';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import ControlEventLine from '#lib/admin/ControlEventLine.svelte';
	import type { projectEvents } from '#lib/remote/warehouses.api.ts';

	let { read }: { read: ReturnType<typeof projectEvents> | null } = $props();

	const answer = $derived(read?.current);
	const events = $derived(answer?.ok ? answer.data : null);
	const denied = $derived(
		read === null || (answer?.ok === false && (answer.status === 401 || answer.status === 403)),
	);
</script>

<section class="mb-6 flex flex-col gap-2">
	<h2 class="text-sm">Governance changes</h2>
	{#if denied}
		<Alert.Root variant="info" size="sm" class="text-[0.8125rem]">
			<Alert.Title>
				Only an estate admin can read the event feed — ask one, or check
				<a class="underline underline-offset-2" href={resolve('/admin/events')}>the estate stream</a
				>.
			</Alert.Title>
		</Alert.Root>
	{:else if answer === undefined}
		<Spinner label="Loading governance changes…" showLabel />
	{:else if events === null}
		<Alert.Root variant="destructive" size="sm" class="text-[0.8125rem]">
			<Alert.Title>Events unavailable right now.</Alert.Title>
		</Alert.Root>
	{:else if events.length === 0}
		<Empty.Root size="sm" align="start" class="py-1">
			<Empty.Title>
				No governance changes on this project since the catalog started: its feed holds only those.
			</Empty.Title>
		</Empty.Root>
	{:else}
		<ul class="m-0 list-none p-0 text-[0.8125rem]">
			{#each events as e (e.event_id)}
				<ControlEventLine event={e} />
			{/each}
		</ul>
		<p class="text-[0.8125rem]">
			<a class="text-primary hover:underline" href={resolve('/admin/events')}
				>All events, live and filterable →</a
			>
		</p>
	{/if}
</section>
