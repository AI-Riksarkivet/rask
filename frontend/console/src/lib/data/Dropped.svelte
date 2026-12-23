<script lang="ts">
	// In place of the page of a table or a namespace that lies in the trash. Key it by the entry's uuid.
	import { Undo2 } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { Subject } from '#lib/access/identity/index.ts';
	import Moment from '#lib/Moment.svelte';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { gateOf, judge } from '#lib/remote/my-permissions.svelte.ts';
	import { MODIFIERS_ONLY } from '#lib/write-failed.ts';
	import Deadline from './Deadline.svelte';
	import type { TrashEntry } from './remote/catalog.api.ts';
	import { RESTORE, restore, sayRestored } from './restore-dropped.ts';

	let {
		entry,
		onrestored,
	}: {
		entry: TrashEntry;
		/** Settles once the page has read the restored object again. */
		onrestored: () => Promise<unknown>;
	} = $props();

	const right = $derived(RESTORE[entry.kind]);
	$effect(() => {
		if (!entry.expired)
			judge([{ kind: entry.kind, id: entry.id, uuid: entry.uuid, relations: [right] }]);
	});
	const gate = $derived(gateOf(entry, right));

	let busy = $state(false);
	let problem = $state<string | null>(null);

	async function run(): Promise<void> {
		if (busy) return;
		busy = true;
		// The page may show another object by the time this is answered.
		const dropped = entry;
		try {
			problem = await restore(dropped);
			if (problem !== null) return;
			sayRestored(dropped);
			await onrestored();
		} finally {
			busy = false;
		}
	}
</script>

<Alert.Root
	variant="warning"
	role="region"
	aria-labelledby="dropped-heading"
	data-testid="dropped-{entry.kind}"
>
	<Alert.Title>
		<h2 id="dropped-heading" class="text-base">
			{#if entry.expired}
				This {entry.kind} was dropped, and it is too late to restore it
			{:else}
				This {entry.kind} was dropped, and can be restored until <Deadline at={entry.expires_at} />
			{/if}
		</h2>
	</Alert.Title>
	<Alert.Description class="flex flex-col items-start gap-3 text-sm">
		<p>
			<Subject value={entry.dropped_by} class="text-foreground" /> dropped it on <Moment
				at={entry.dropped_at}
			/>.
			{#if entry.expired}
				It could be restored until <Moment at={entry.expires_at} />. Its data is being deleted.
			{:else if entry.kind === 'table'}
				A restore brings back its data, its versions and who may reach it. After the deadline its
				data is deleted.
			{:else}
				A restore brings it back with the tables that were dropped with it, and who may reach them.
				After the deadline their data is deleted.
			{/if}
		</p>
		{#if gate.state === 'refused' && !entry.expired}
			<p>You may not restore it: {MODIFIERS_ONLY}.</p>
		{/if}
		{#if problem}
			<Alert.Root live="assertive" variant="destructive" size="sm" data-testid="undrop-problem">
				<Alert.Title>{problem}</Alert.Title>
			</Alert.Root>
		{/if}
		{#if gate.state === 'allowed' && !entry.expired}
			<Button size="sm" disabled={busy} onclick={run}>
				<Undo2 aria-hidden="true" />
				{busy ? 'Restoring…' : `Restore this ${entry.kind}`}
			</Button>
		{/if}
	</Alert.Description>
</Alert.Root>
{#if !entry.expired}<WriteGateNote gates={[gate]} />{/if}
