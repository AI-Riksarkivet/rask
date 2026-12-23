<script lang="ts">
	// Shown where the catalog does not know a table: it offers to undrop it when the trash still holds it and the reader
	// may undrop it.
	//
	// Only a 404 or an empty list from the trash means that there is nothing to recover. While the read is out, or after
	// it failed, the card must not say that the data is gone.
	import type { Snippet } from 'svelte';
	import { Undo2 } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { Spinner } from '@ui-kit/core/spinner';
	import { formatZoned } from '@ui-kit/core/utils';
	import { Subject } from '#lib/access/identity/index.ts';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { fetchTableTasks, undropTable, type TrashEntry } from '../remote/catalog.api';
	import { newestDrop } from '../trash';

	let {
		table,
		onrecovered,
		absent,
	}: {
		table: string;
		onrecovered: () => Promise<void>;
		/** Shown when the trash holds no table of this name that the reader may see. */
		absent: Snippet;
	} = $props();

	let recovering = $state(false);
	let recoverError = $state<string | null>(null);
	// Hides the offer while the parent reads the table again.
	let recovered = $state(false);

	const tasks = $derived(fetchTableTasks(table));
	// The read first shows the answer kept from an earlier visit, whose record may since be restored or expired. Only
	// this visit's own answer is used.
	const visit = $derived(tasks.visit());
	const probe = $derived.by(
		():
			| { state: 'loading' }
			| { state: 'done'; entry: TrashEntry | null }
			| { state: 'failed'; detail: string } => {
			if (!visit.settled) return { state: 'loading' };
			if (tasks.error !== undefined) return { state: 'failed', detail: String(tasks.error) };
			const res = visit.current;
			if (res === undefined) return { state: 'loading' };
			if (res.ok) return { state: 'done', entry: newestDrop(res.data) ?? null };
			if (res.status === 404) return { state: 'done', entry: null };
			return { state: 'failed', detail: res.detail };
		},
	);
	const dropped = $derived(probe.state === 'done' && !recovered ? probe.entry : null);

	const gates = gatesFor(
		() => (dropped && !dropped.expired ? { kind: 'table', id: table, uuid: dropped.uuid } : null),
		['can_drop'],
	);
	const undrop = $derived(gates.of('can_drop').state);

	async function recover(uuid: string): Promise<void> {
		if (recovering) return;
		recovering = true;
		recoverError = null;
		try {
			const res = await undropTable({ table, uuid });
			if (res.ok) {
				recovered = true;
				await onrecovered();
				return;
			}
			recoverError = res.detail;
		} finally {
			recovering = false;
		}
	}
</script>

{#if probe.state === 'loading'}
	<div class="py-8">
		<Spinner label="Checking whether this table is recoverable…" showLabel />
	</div>
{:else if probe.state === 'failed'}
	<Alert.Root variant="destructive" class="my-6">
		<Alert.Title>
			Could not read this table's trash record — recovery may still be possible. This is a read
			failure, not a verdict on your data.
		</Alert.Title>
		<!-- The status is not shown, because it is 0 when the catalog cannot be reached. -->
		<Alert.Description>{probe.detail}</Alert.Description>
	</Alert.Root>
{:else if dropped}
	<Alert.Root variant="warning" role="region" aria-labelledby="recover-heading" class="my-6">
		<Alert.Title>
			<h2 id="recover-heading" class="m-0 text-[0.9375rem]">
				{dropped.expired
					? 'This table was dropped, and can no longer be recovered'
					: 'This table was dropped — and is still recoverable'}
			</h2>
		</Alert.Title>
		<Alert.Description class="gap-2 text-sm">
			{#if !dropped.expired}
				<p class="text-foreground m-0">
					Its bytes were never deleted. Recovering re-registers them at
					<code class="font-mono">{dropped.location}</code>.
				</p>
			{/if}
			<p class="m-0">
				Dropped by <Subject value={dropped.dropped_by} />
				on {formatZoned(dropped.dropped_at)} · {dropped.expired ? 'was' : ''} recoverable until
				<strong class="text-foreground font-normal">{formatZoned(dropped.expires_at)}</strong>.
				After that its data is deleted.
			</p>
			{#if undrop === 'refused'}
				<p class="m-0">Recovering it takes the right to drop it, which you do not hold.</p>
			{/if}
			{#if recoverError}
				<Alert.Root
					live="assertive"
					variant="destructive"
					size="sm"
					class="text-[0.8125rem]"
					data-testid="undrop-problem"
				>
					<Alert.Title>{recoverError}</Alert.Title>
				</Alert.Root>
			{/if}
			{#if undrop === 'allowed'}
				<Button size="sm" disabled={recovering} onclick={() => recover(dropped.uuid)}>
					<Undo2 size={14} />
					{recovering ? 'Recovering…' : 'Undrop this table'}
				</Button>
			{/if}
		</Alert.Description>
	</Alert.Root>
	<WriteGateNote gates={gates.all} />
{:else}
	{@render absent()}
{/if}
