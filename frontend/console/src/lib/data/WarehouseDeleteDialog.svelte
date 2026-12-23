<script lang="ts">
	// Confirms a warehouse's delete, for which its name must be typed. Mount it afresh for each opening, or a choice made
	// for one warehouse carries over to the next.
	//
	// The first try asks for nothing more. A refusal then offers what would lift it: `cascade`, which drops the
	// warehouse's namespaces with every table and namespace inside them and ends the restoring of what was dropped
	// before, or `force`, which overrides deletion protection, of the warehouse and of what a cascade drops, but no
	// permission. A cascade does not lift the refusal over files that wait for the purge. `purge_bucket` deletes the
	// files too, so the bucket's name must be typed as well.
	import { holdOf, protectedObject, type Hold } from '#lib/api/client.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { plural } from '#lib/plural.ts';
	import { unlessBusy } from '#lib/unless-busy.ts';
	import { writeFailed } from '#lib/write-failed.ts';
	import * as Alert from '@ui-kit/core/alert';
	import { namesMatch } from '@ui-kit/core/confirm-by-name';
	import * as Field from '@ui-kit/core/field';
	import { Dialog } from '@ui-kit/core/dialog';
	import { Button } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import { Input } from '@ui-kit/core/input';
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
	/** What the last refusal over the warehouse's contents named. */
	let hold = $state.raw<Hold | null>(null);
	let blockedByProtection = $state(false);
	let cascade = $state(false);
	let force = $state(false);
	let purge = $state(false);
	let bucketTyped = $state('');
	let typed = $state('');
	let nameField = $state<HTMLInputElement | null>(null);
	const armed = $derived(
		warehouse !== null &&
			namesMatch(typed, warehouse.id) &&
			(!purge || namesMatch(bucketTyped, warehouse.bucket)),
	);

	async function submit(): Promise<void> {
		const target = warehouse;
		if (busy || !target || !armed) return;
		busy = true;
		problem = null;
		try {
			const res = await deleteWarehouse({
				id: target.id,
				cascade,
				purgeBucket: purge,
				force,
			});
			if (res.ok) {
				toast.success(`Deleted the warehouse ${res.data.id}`, {
					description: doneInWords(res.data),
				});
				open = false;
				ondeleted?.();
				return;
			}
			problem = writeFailed(
				// The catalog answers a refused delete 404, so that it does not tell whether the warehouse exists.
				res.status === 404 ? { ...res, status: 403 } : res,
				{
					act: 'delete this warehouse',
					maybe: 'it may have been deleted',
					rule: 'only an admin of its project may',
				},
			);
			if (res.status === 409) {
				const named = holdOf(res);
				if (named) {
					hold = named;
					problem = heldInWords(named);
					// The consent was given to the loss named before this refusal.
					cascade = false;
				}
				const stopped = protectedObject(res);
				if (stopped) {
					blockedByProtection = true;
					problem =
						stopped.id === target.id
							? 'Not deleted: the warehouse is protected.'
							: `Not deleted: the ${stopped.kind === 'table' ? 'table' : 'namespace'} ${catalogPath(stopped.id)} in it is protected.`;
				}
			}
		} finally {
			busy = false;
		}
	}

	/** From the answer, because what was done can be less than what was asked. */
	function doneInWords(r: DeletedWarehouse): string {
		const gone = [
			r.namespaces_dropped.length && plural(r.namespaces_dropped.length, 'namespace'),
			r.tables_removed.length && plural(r.tables_removed.length, 'table'),
		].filter(Boolean);
		const went = gone.length === 0 ? '' : `${gone.join(' and ')} went with it. `;
		if (r.bucket_missing) return `${went}Its bucket ${r.bucket} was gone already.`;
		return r.bucket_purged
			? `${went}Its bucket ${r.bucket} is deleted, with everything in it.`
			: `${went}Its bucket ${r.bucket} stays, with the files in it.`;
	}

	function heldInWords({ kind, names }: Hold): string {
		if (kind === 'children') return 'Not deleted: this warehouse is not empty.';
		if (kind === 'trash') {
			// The catalog names two dropped objects of one name once, so no number is said.
			return 'Not deleted: what was dropped in this warehouse can still be restored.';
		}
		return `Not deleted: the files of ${plural(names.length, 'table')} that ${names.length === 1 ? 'was' : 'were'} dropped for good are still in the bucket, and maintenance has yet to delete them.`;
	}

	const OPTION = 'flex flex-col gap-1.5 rounded-lg border px-3 py-2.5';
	const CHECK = 'text-foreground flex items-center gap-2';
</script>

<Dialog.Root
	bind:open={
		() => open,
		unlessBusy(
			() => busy,
			(next) => (open = next),
		)
	}
>
	<!-- The first control is the choice to delete the bucket, which must not be the one that has the focus. -->
	<Dialog.Content
		onOpenAutoFocus={(event) => {
			event.preventDefault();
			nameField?.focus();
		}}
	>
		{#if warehouse}
			<Dialog.Title>Delete warehouse {warehouse.id}</Dialog.Title>
			<Dialog.Description>
				The warehouse leaves the catalog, with who may reach it. Its bucket <strong
					>{warehouse.bucket}</strong
				> and the files in it stay unless you delete them below, and nobody else can take the name or
				the bucket. Creating the warehouse again opens it on the same bucket, without what is deleted
				with it now.
			</Dialog.Description>

			<div class="text-muted-foreground flex flex-col gap-3 text-sm">
				{#if problem}
					<Alert.Root live="assertive" variant="destructive" size="sm" class="text-sm">
						<Alert.Title data-testid="delete-problem">{problem}</Alert.Title>
					</Alert.Root>
				{/if}

				{#if hold}
					<section class={OPTION} data-testid="delete-hold">
						{#if hold.kind === 'children'}
							<label class={CHECK}>
								<Checkbox bind:checked={cascade} />
								<span>Delete these too, and everything in them</span>
							</label>
						{:else if hold.kind === 'trash'}
							<label class={CHECK}>
								<Checkbox bind:checked={cascade} />
								<span>Give up restoring these</span>
							</label>
						{:else}
							<p class="text-foreground m-0">
								Dropped for good, with files that are still in the bucket
							</p>
						{/if}
						<ul class="text-foreground m-0 pl-[18px]" data-testid="hold-names">
							{#each hold.names as name, i (i)}
								<li>{catalogPath(name)}</li>
							{/each}
						</ul>
						<p class="m-0">
							{#if hold.kind === 'children'}
								None of it can be restored afterwards, and neither can what was dropped in this
								warehouse before. While the bucket stays, its files stay too, and a table can be
								registered again from them.
							{:else if hold.kind === 'trash'}
								Once the warehouse is deleted, they can no longer be restored. While the bucket
								stays, their files stay too, and a table can be registered again from them. To keep
								one, close this and restore it from the trash on the warehouse’s page.
							{:else}
								Try again once maintenance has deleted them, or delete the bucket too.
							{/if}
						</p>
					</section>
				{/if}

				{#if blockedByProtection}
					<section class={OPTION}>
						<label class={CHECK}>
							<Checkbox bind:checked={force} />
							<span>Delete them although they are protected</span>
						</label>
						<p class="m-0">
							Protection stops a delete by mistake. This overrides it, for the warehouse and for
							everything in it.
						</p>
					</section>
				{/if}

				<section class="{OPTION} border-destructive/40">
					<label class={CHECK}>
						<Checkbox bind:checked={purge} />
						<span>Delete its bucket too, for good</span>
					</label>
					<p class="m-0">
						Everything in {warehouse.bucket} is deleted then, and so is what its tables keep elsewhere.
						It cannot be undone, and nothing else here deletes data.
					</p>
					{#if purge}
						<Field.Root label="Type {warehouse.bucket} to confirm" class="mt-1">
							{#snippet children(control)}
								<Input
									{...control}
									bind:value={bucketTyped}
									autocomplete="off"
									spellcheck={false}
								/>
							{/snippet}
						</Field.Root>
					{/if}
				</section>
			</div>

			<form
				class="flex flex-col gap-4"
				onsubmit={(e) => {
					e.preventDefault();
					void submit();
				}}
			>
				<Field.Root label="Type {warehouse.id} to confirm">
					{#snippet children(control)}
						<Input
							{...control}
							bind:ref={nameField}
							bind:value={typed}
							autocomplete="off"
							spellcheck={false}
						/>
					{/snippet}
				</Field.Root>
				<div class="flex justify-end gap-2">
					<Button variant="ghost" disabled={busy} onclick={() => (open = false)}>Cancel</Button>
					<Button type="submit" variant="destructive" disabled={busy || !armed}>
						{busy ? 'Deleting…' : purge ? 'Delete warehouse and bucket' : 'Delete warehouse'}
					</Button>
				</div>
			</form>
		{/if}
	</Dialog.Content>
</Dialog.Root>
