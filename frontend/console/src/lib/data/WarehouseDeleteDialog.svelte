<script lang="ts">
	import { holdOf, refusedAsProtected, type Hold } from '#lib/api/client.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { plural } from '#lib/plural.ts';
	import * as Alert from '@ui-kit/core/alert';
	import * as Field from '@ui-kit/core/field';
	// Confirms a warehouse's delete. Mount it afresh for each opening, or a choice made for one warehouse carries over
	// to the next.
	//
	// The first try asks for nothing extra. A refusal then offers what would lift it: `cascade`, which drops the
	// warehouse's namespaces with every table and namespace inside them and ends the recovery of what was dropped
	// before, or `force`, which overrides deletion protection, of the warehouse and of what a cascade drops, but no
	// permission. A cascade does not lift the refusal over files that wait for the purge. `purge_bucket` cannot be
	// undone, so the bucket's name must be typed.
	import { Dialog } from '@ui-kit/core/dialog';
	import { Button } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import { Input } from '@ui-kit/core/input';
	import { onDestroy } from 'svelte';
	import { toast } from '@ui-kit/core/toast';
	import type { Warehouse } from './catalog';
	import { deleteWarehouse, type DeletedWarehouse } from './remote/warehouses.api';

	let {
		open = $bindable(false),
		warehouse,
		ondeleted,
	}: {
		open?: boolean;
		/** `null` draws an empty dialog. */
		warehouse: Warehouse | null;
		ondeleted?: () => void;
	} = $props();

	let busy = $state(false);
	let problem = $state<string | null>(null);
	let problemStatus = $state(0);
	/** What the last refusal over the warehouse's contents named. */
	let hold = $state.raw<Hold | null>(null);
	let blockedByProtection = $state(false);
	let cascade = $state(false);
	let force = $state(false);
	let purge = $state(false);
	let bucketTyped = $state('');

	/** Editing the typed name after checking the box takes the purge back. */
	const purgeArmed = $derived(purge && !!warehouse && bucketTyped === warehouse.bucket);
	const canConfirmPurge = $derived(!!warehouse && bucketTyped === warehouse.bucket);

	// The dialog can close while the delete is out. A refusal that comes later is dropped; a success is still reported.
	let closed = false;
	onDestroy(() => (closed = true));

	function close(): void {
		closed = true;
		open = false;
	}

	function onOpenChange(next: boolean): void {
		if (!next) closed = true;
	}

	async function submit(): Promise<void> {
		const target = warehouse;
		if (busy || !target) return;
		busy = true;
		problem = null;
		problemStatus = 0;
		try {
			const res = await deleteWarehouse({
				id: target.id,
				cascade,
				purgeBucket: purgeArmed,
				force,
			});
			if (res.ok) {
				// Said from the answer: what was done can be less than what was asked.
				const r = res.data;
				const parts = [
					r.namespaces_dropped.length
						? `dropped ${plural(r.namespaces_dropped.length, 'namespace')} (${r.namespaces_dropped.join(', ')})`
						: 'no namespaces dropped',
					r.tables_removed.length
						? `removed ${plural(r.tables_removed.length, 'table')}`
						: 'no tables removed',
					`revoked ${plural(r.tuples_revoked, 'grant')}`,
					bucketInWords(r),
				];
				toast.success(`Deleted warehouse ${r.id}: ${parts.join('; ')}.`);
				if (!closed) close();
				ondeleted?.();
				return;
			}
			if (closed) return;
			problem = res.detail;
			problemStatus = res.status;
			if (res.status === 409) {
				const named = holdOf(res);
				if (named) {
					hold = named;
					problem = heldInWords(named);
					// The consent was given to the loss named before this refusal.
					cascade = false;
				}
				if (refusedAsProtected(res)) blockedByProtection = true;
			}
		} finally {
			busy = false;
		}
	}

	function bucketInWords(r: DeletedWarehouse): string {
		if (r.bucket_missing) return `bucket ${r.bucket} no longer existed`;
		return r.bucket_purged
			? `purged bucket ${r.bucket} and the ${plural(r.objects_purged, 'object version')} in it`
			: `bucket ${r.bucket} kept`;
	}

	function heldInWords({ kind, names }: Hold): string {
		if (kind === 'children') return 'Not deleted: this warehouse is not empty.';
		if (kind === 'trash') {
			// The catalog names two dropped objects of one name once, so no number is said.
			return 'Not deleted: this warehouse’s trash holds dropped objects that can still be restored.';
		}
		return `Not deleted: the files of ${plural(names.length, 'destroyed table')} are still in the bucket, waiting for maintenance to delete them.`;
	}

	const OPTION = 'border-border flex flex-col gap-1.5 rounded-sm border px-2.5 py-2';
	const CHECK = 'text-foreground flex items-center gap-2';
</script>

<Dialog.Root bind:open {onOpenChange}>
	<Dialog.Content>
		{#if warehouse}
			<Dialog.Title>Delete warehouse {warehouse.id}</Dialog.Title>
			<Dialog.Description>
				Removes the warehouse’s entry in the catalog and the access grants on it. Without the purge
				below, the bucket <code>{warehouse.bucket}</code> and its files stay, and the name {warehouse.id}
				and the bucket stay reserved: creating the same warehouse again brings it back, without anything
				you removed with it.
			</Dialog.Description>

			<div class="text-muted-foreground flex flex-col gap-3 text-sm">
				{#if problem}
					<Alert.Root live="assertive" variant="destructive" size="sm" class="text-sm">
						<Alert.Title data-testid="delete-problem">{problem}</Alert.Title>
					</Alert.Root>
					{#if problemStatus === 404}
						<p class="m-0">
							The catalog answers the same for a warehouse that does not exist and one you may not
							administer, so nobody can probe which ids exist.
						</p>
					{/if}
				{/if}

				{#if hold}
					<section class={OPTION} data-testid="delete-hold">
						{#if hold.kind === 'children'}
							<label class={CHECK}>
								<Checkbox bind:checked={cascade} />
								<span>Also remove these and everything in them</span>
							</label>
						{:else if hold.kind === 'trash'}
							<label class={CHECK}>
								<Checkbox bind:checked={cascade} />
								<span>Give up restoring these</span>
							</label>
						{:else}
							<p class="text-foreground m-0">
								Destroyed tables whose files are still in the bucket
							</p>
						{/if}
						<ul class="text-foreground m-0 pl-[18px]" data-testid="hold-names">
							{#each hold.names as name, i (i)}
								<li>{catalogPath(name)}</li>
							{/each}
						</ul>
						<p class="m-0">
							{#if hold.kind === 'children'}
								Every namespace and table inside them leaves the catalog too, with the access grants
								on them. None of it goes to the trash, and neither it nor anything dropped from this
								warehouse earlier can be restored. Without the purge the files stay in the bucket,
								and a table can be registered again.
							{:else if hold.kind === 'trash'}
								Once the warehouse is deleted, they can no longer be restored. Without the purge
								their files stay in the bucket, and a table can be registered again. To keep one,
								close this and restore it from the trash on the warehouse’s page.
							{:else}
								Try again once maintenance has deleted them, or destroy the whole bucket below.
							{/if}
						</p>
					</section>
				{/if}

				{#if blockedByProtection}
					<section class={OPTION}>
						<label class={CHECK}>
							<Checkbox bind:checked={force} aria-label="Override deletion protection (force)" />
							<span>Override deletion protection</span>
						</label>
						<p class="m-0">
							Force turns off the <code>protected</code> flag and nothing else. It is not an authorization
							override: the project admin role is still required, checked the same with or without it.
						</p>
					</section>
				{/if}

				<section class="{OPTION} border-destructive/40">
					<p class="text-foreground m-0">Permanently destroy the bucket</p>
					<Field.Root
						label="Type the bucket name to confirm the purge"
						description={`Deletes every object in ${warehouse.bucket} and the bucket itself, and the data its tables keep elsewhere. This cannot be undone, and nothing else here deletes data.`}
					>
						{#snippet children(control)}
							<Input
								{...control}
								class="w-64 font-mono text-sm"
								bind:value={bucketTyped}
								placeholder={warehouse.bucket}
								autocomplete="off"
							/>
						{/snippet}
					</Field.Root>
					<label class={CHECK}>
						<Checkbox
							bind:checked={purge}
							disabled={!canConfirmPurge}
							aria-label="Purge the bucket permanently"
						/>
						<span class={{ 'text-muted-foreground': !canConfirmPurge }}
							>Purge {warehouse.bucket} permanently</span
						>
					</label>
				</section>
			</div>

			<div class="flex justify-end gap-2">
				<Button variant="ghost" disabled={busy} onclick={close}>Cancel</Button>
				<Button variant="destructive" disabled={busy} onclick={submit}>
					{busy ? 'Deleting…' : purgeArmed ? 'Delete and purge bucket' : 'Delete warehouse'}
				</Button>
			</div>
		{/if}
	</Dialog.Content>
</Dialog.Root>
