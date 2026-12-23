<script lang="ts">
	// Confirms a namespace's drop. Mount it afresh for each opening, or the cascade choice carries over to the next
	// namespace.
	import { untrack } from 'svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { AlertDialog } from '@ui-kit/core/alert-dialog';
	import { buttonVariants } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import { holdOf } from '#lib/api/client.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import Link from '#lib/Link.svelte';
	import { warehouseHref } from '#lib/scope.ts';
	import { warehouseOf } from '#lib/api/identifiers.ts';
	import { dropRecoveryText } from './drop-recovery';
	import { DropRecoveryRead } from './drop-recovery-read.svelte.ts';
	import type { Banner } from './NamespaceCreateForm.svelte';
	import { dropNamespace } from './remote/namespace.api';
	import { fetchWarehouseCounts } from './remote/warehouses.api';
	import { plural } from '#lib/plural.ts';

	let {
		open = $bindable(),
		project,
		ns,
		busy = $bindable(),
		onresult,
		onchanged,
		ondone,
	}: {
		open: boolean;
		project: string;
		ns: string;
		/** Shared with the create, so that the page sends one write at a time. */
		busy: boolean;
		onresult: (banner: Banner | null) => void;
		onchanged: () => Promise<void>;
		/** The drop was answered, or failed, and the dialog has closed. */
		ondone: () => void;
	} = $props();

	let cascade = $state(false);
	/** The dropped objects a refusal named, whose recovery the drop would have ended. */
	let restorable = $state.raw<string[]>([]);
	const inside = $derived(fetchWarehouseCounts({ warehouse: warehouseOf(ns), namespace: ns }));
	const counts = $derived(inside.current?.ok ? inside.current.data : null);
	// Whether a cascade can be undone depends on the warehouse.
	const recovery = new DropRecoveryRead();
	untrack(() => void recovery.load(ns));

	function fail(status: number, detail: string): void {
		if (status === 401) onresult({ tone: 'fail', text: 'Sign in to drop a namespace.' });
		else if (status === 403)
			onresult({
				tone: 'fail',
				text: `Denied: dropping ${ns} needs the modify access level (can_delete).`,
			});
		else if (status === 0)
			onresult({
				tone: 'fail',
				text: 'The catalog could not be reached, so the drop was not made.',
			});
		else onresult({ tone: 'fail', text: detail });
	}

	async function confirm(): Promise<void> {
		if (busy) return;
		busy = true;
		restorable = [];
		onresult(null);
		try {
			const res = await dropNamespace({ namespace: ns, cascade });
			if (res.ok) {
				onresult({ tone: 'ok', text: `namespace ${ns} dropped${cascade ? ' (cascade)' : ''}` });
				await onchanged();
			} else {
				const hold = holdOf(res);
				if (hold?.kind === 'trash') restorable = hold.names;
				else fail(res.status, res.detail);
			}
		} catch (err) {
			onresult({ tone: 'fail', text: `drop response drifted from the contract: ${String(err)}` });
		} finally {
			busy = false;
			// Bits UI's `AlertDialog.Action` does not close the dialog, and one left open could send the drop twice. It
			// stays open only on the refusal it explains, which changed nothing.
			if (restorable.length === 0) {
				open = false;
				ondone();
			}
		}
	}
</script>

<AlertDialog.Root bind:open>
	<AlertDialog.Content>
		<AlertDialog.Title>Drop namespace {ns}</AlertDialog.Title>
		<AlertDialog.Description>
			This drops <span class="font-mono">{ns}</span> from the catalog. By default a namespace that
			still holds something is refused, and an empty one is removed for good. Tick Cascade to also
			drop everything inside it.
			{#if !cascade || recovery.current?.kind === 'permanent'}
				Whatever was dropped from it earlier can then no longer be restored.
			{/if}
			{#if cascade}
				A cascade drops it and its tables
				{#if recovery.current}{dropRecoveryText(recovery.current)}.{:else}(reading how long they
					stay recoverable…).{/if}
			{/if}
		</AlertDialog.Description>
		{#if restorable.length > 0}
			<Alert.Root live="assertive" variant="destructive" data-testid="drop-hold">
				<Alert.Title>
					Not dropped: {restorable.length} dropped object{restorable.length === 1 ? '' : 's'} can still
					be restored into this namespace.
				</Alert.Title>
				<Alert.Description>
					<ul class="m-0 pl-[18px]">
						{#each restorable as name, i (i)}
							<li>{catalogPath(name)}</li>
						{/each}
					</ul>
					<p class="m-0">
						Restore them first, from the trash on
						<Link class="underline" href={warehouseHref(project, warehouseOf(ns))}
							>the warehouse’s page</Link
						>. In a warehouse that keeps what is dropped, Cascade also works: the namespace then
						goes to the trash with them.
					</p>
				</Alert.Description>
			</Alert.Root>
		{/if}
		<label class="text-foreground flex items-center gap-2 text-sm">
			<Checkbox bind:checked={cascade} disabled={busy} />
			Cascade — also drop {#if counts}the {plural(counts.tables, 'table')} and {plural(counts.namespaces, 'namespace')} inside{:else}everything inside{/if}
		</label>
		<div class="flex justify-end gap-2">
			<AlertDialog.Cancel disabled={busy}>Cancel</AlertDialog.Cancel>
			<AlertDialog.Action
				class={buttonVariants({ variant: 'destructive' })}
				disabled={busy}
				onclick={confirm}
			>
				Drop
			</AlertDialog.Action>
		</div>
	</AlertDialog.Content>
</AlertDialog.Root>
