<script lang="ts">
	// The newest control events on a project and what lies in it. The catalog answers them to an estate admin
	// alone, so the page passes `read` as null for anyone else, who is told why. One answer holds the newest 512 of the
	// whole estate, so a busy estate can push this project's changes out of it, and the page says so.
	import { resolve } from '$app/paths';
	import * as Alert from '@ui-kit/core/alert';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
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
				None of the estate’s newest 512 changes is on this project or anything in it. Older ones are
				not read here.
			</Empty.Title>
		</Empty.Root>
	{:else}
		<ul class="m-0 list-none p-0 text-[0.8125rem]">
			{#each events as e (e.event_id)}
				<ControlEventLine event={e} />
			{/each}
		</ul>
		<p class="text-muted-foreground text-[0.8125rem]">
			At most the 10 newest changes on this project and what lies in it, from the estate’s newest
			512. Older ones are not read here.
		</p>
		<p class="text-[0.8125rem]">
			<a class="text-primary hover:underline" href={resolve('/admin/events')}
				>All events, live and filterable →</a
			>
		</p>
	{/if}
</section>
