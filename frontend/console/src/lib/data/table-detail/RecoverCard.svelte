<script lang="ts">
	// #75 recovery — shown on the table-detail 404, exactly where a dropped table's owner lands.
	// `recoverable` is the catalog's own trash record: if one exists the bytes are still there and
	// the deadline is real.
	//
	// THE PROBE IS ITS OWN STATE, not an absent record (#147): while the lookup is in flight, or after
	// it failed, the card must not say the data is gone. The catalog's trash route
	// (`GET /management/v1/table/{id}/tasks`) answers 404 when there is no trash record the caller
	// may see, a definite answer that discloses nothing, and the not-registered copy renders for it.
	// An unreachable catalog (status 0), a 5xx or any other refusal is a read failure and reads as one.
	//
	// Split out of TableDetail.svelte (#98). The parent renders it under the 404 branch and passes
	// `onrecovered` — the undrop bumps the registry, so the parent re-reads the detail.
	import { Undo2 } from '@lucide/svelte';
	import * as Alert from '@riksarkivet/ui/alert';
	import { Button } from '@riksarkivet/ui/button';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { formatZoned } from '@riksarkivet/ui/utils';
	import { Subject } from '#lib/access/identity/index.ts';
	import { fetchTableTasks, undropTable, type TrashEntry } from '../remote/catalog.api';

	let { table, onrecovered }: { table: string; onrecovered: () => Promise<void> } = $props();

	let recovering = $state(false);
	let recoverError = $state<string | null>(null);
	// A successful undrop leaves no record to offer while the parent re-reads the detail.
	let recovered = $state(false);

	// Only asked for on the 404 (the parent's mount condition), so a live table never pays a
	// round-trip for a question that cannot apply to it. The parent keys this card by table, and the
	// read is held per table, so one table's record never shows on another's card.
	const tasks = $derived(fetchTableTasks(table));
	// The read keeps an earlier visit's answer and re-reads; a trash record is offered only from the
	// answer read for this card, so a record since undropped or expired is never offered for a moment.
	const visit = $derived(tasks.visit());
	// Deliberately NOT a `'loading'` sentinel inside the `TrashEntry | null` union: that string is
	// TRUTHY, so the recover branch would render for it and read fields a string does not have. A read
	// that rejected (a dropped connection, a page-level failure) is a read failure, never "Checking…"
	// for ever.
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
			// VERBATIM, like every other refusal in this estate — the catalog names the reason (an
			// expired grace period reads differently from a permission denial, and both matter here).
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
		<!-- VERBATIM, never a synthesised "HTTP {status}": `upstreamJSON` maps an unreachable catalog to
		     status 0, which would print the meaningless "HTTP 0". Same rule the undrop refusal follows. -->
		<Alert.Description>{probe.detail}</Alert.Description>
	</Alert.Root>
{:else if recoverable}
	<!-- A region, not an alert: the page's own subject, read in order rather than announced. -->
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
