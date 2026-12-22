<script lang="ts">
	// Shown where the catalog does not know a table: it offers to undrop it when the trash still holds it.
	//
	// Only a 404 or an empty list from the trash means that there is nothing to recover. While the read is out, or after
	// it failed, the card must not say that the data is gone.
	import { Undo2 } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import { formatZoned } from '@ui-kit/core/utils';
	import { Subject } from '#lib/access/identity/index.ts';
	import { fetchTableTasks, undropTable, type TrashEntry } from '../remote/catalog.api';

	let { table, onrecovered }: { table: string; onrecovered: () => Promise<void> } = $props();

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
			if (res.ok) return { state: 'done', entry: res.data[0] ?? null };
			if (res.status === 404) return { state: 'done', entry: null };
			return { state: 'failed', detail: res.detail };
		},
	);
	const recoverable = $derived(probe.state === 'done' && !recovered ? probe.entry : null);

	async function recover(): Promise<void> {
		if (recovering) return;
		recovering = true;
		recoverError = null;
		try {
			const res = await undropTable({ table });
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
{:else if recoverable}
	<Alert.Root variant="warning" role="region" aria-labelledby="recover-heading" class="my-6">
		<Alert.Title>
			<h2 id="recover-heading" class="m-0 text-[0.9375rem]">
				This table was dropped — and is still recoverable
			</h2>
		</Alert.Title>
		<Alert.Description class="gap-2 text-sm">
			<p class="text-foreground m-0">
				Its bytes were never deleted. Recovering re-registers them at
				<code class="font-mono">{recoverable.location}</code>.
			</p>
			<p class="m-0">
				Dropped by <Subject value={recoverable.dropped_by} />
				on {formatZoned(recoverable.dropped_at)} · recoverable until
				<strong class="text-foreground font-normal">{formatZoned(recoverable.expires_at)}</strong>,
				after which the maintenance sweep reports it for reclamation.
			</p>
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
			<Button size="sm" disabled={recovering} onclick={recover}>
				<Undo2 size={14} />
				{recovering ? 'Recovering…' : 'Undrop this table'}
			</Button>
		</Alert.Description>
	</Alert.Root>
{:else}
	<Empty.Root align="start" class="px-0 md:px-0">
		<Empty.Description
			>The catalog registers no table by this name, so there is no detail to show.</Empty.Description
		>
	</Empty.Root>
{/if}
