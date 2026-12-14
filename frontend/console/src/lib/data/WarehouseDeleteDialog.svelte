<script lang="ts">
	import { heldChildren, refusedAsProtected } from '#lib/api/client.ts';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Field from '@riksarkivet/ui/field';
	// The warehouse DESTROY door's confirmation (`DELETE /management/v1/warehouses/{id}`), and the shape of it is
	// the point: the catalog's three opt-ins never share a default, so neither does this dialog.
	//
	//   1. It opens with NOTHING selected and tries the plain delete — the recoverable one. A warehouse
	//      that still holds namespaces refuses 409 with a detail that names them, and that refusal is
	//      rendered verbatim, because it is written to be actionable and already names the fix.
	//   2. `cascade` is offered ONLY after such a refusal, and it lists exactly the namespaces the
	//      refusal named. Offering it up front would be asking for consent to drop things nobody has
	//      been shown.
	//   3. `purge_bucket` is the only irreversible step in the whole surface, so it costs the user the
	//      bucket's NAME, typed. A checkbox is too cheap for bytes that do not come back.
	//   4. `force` appears ONLY when the refusal says the warehouse is protected, and says plainly what
	//      it does and does not turn off: the protection flag, never the authorization.
	//
	// Nothing is remembered between opens: the page mounts the dialog afresh for each. Consent given for
	// one warehouse (or one attempt) is not consent for the next.
	import { Dialog } from '@riksarkivet/ui/dialog';
	import { Button } from '@riksarkivet/ui/button';
	import { Checkbox } from '@riksarkivet/ui/checkbox';
	import { Input } from '@riksarkivet/ui/input';
	import { onDestroy } from 'svelte';
	import { toast } from '@riksarkivet/ui/toast';
	import type { Warehouse } from './catalog';
	import { deleteWarehouse } from './remote/warehouses.api';

	let {
		open = $bindable(false),
		warehouse,
		ondeleted,
	}: {
		open?: boolean;
		/** The row being deleted. `null` renders nothing — the dialog is opened WITH a target. */
		warehouse: Warehouse | null;
		/** Fired after a confirmed 200, so the list can re-read without waiting for the control tick. */
		ondeleted?: () => void;
	} = $props();

	let busy = $state(false);
	/** The last RFC 9457 `detail`, rendered verbatim. Never rewritten, never summarised. */
	let problem = $state<string | null>(null);
	let problemStatus = $state(0);
	/** The `holds` of a 409 that reported bound namespaces — what a cascade would actually drop. */
	let bound = $state<string[]>([]);
	/** Set by a 409 that reported the `protected` flag — the only thing `force` can turn. */
	let blockedByProtection = $state(false);
	let cascade = $state(false);
	let force = $state(false);
	let purge = $state(false);
	let bucketTyped = $state('');

	/** The purge is armed only while the typed name still MATCHES. Editing the field after checking the
	 *  box disarms it — the consent is to destroy *this* bucket, not to have once typed its name. */
	const purgeArmed = $derived(purge && !!warehouse && bucketTyped === warehouse.bucket);
	const canConfirmPurge = $derived(!!warehouse && bucketTyped === warehouse.bucket);

	// The page mounts this dialog once per opening, so nothing here outlives the opening it was made in.
	// An answer can still land after its opening closed (Escape, the overlay or the close button while the
	// delete is out): `closed` marks that, and such an answer sets no refusal, since the dialog it would
	// argue in is gone. A delete that did go through is still reported, because the warehouse is gone.
	let closed = false;
	onDestroy(() => (closed = true));

	function close(): void {
		closed = true;
		open = false;
	}

	function onOpenChange(next: boolean): void {
		if (!next) closed = true;
	}

	// The catalog's emptiness refusal names what blocks the delete in its `holds` member. The warehouse
	// page lists the same namespaces, but the refusal is what the cascade would take AT THE MOMENT it was
	// refused, so the opt-in names exactly these. A refusal that names none still renders verbatim, and
	// the cascade opt-in is not offered, because we could not say what it would drop.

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
				// Built from the RESPONSE, never from the request: the catalog reports each store
				// separately precisely so a partial outcome is diagnosable instead of assumed.
				const r = res.data;
				const plural = (n: number, one: string) => `${n} ${one}${n === 1 ? '' : 's'}`;
				const parts = [
					r.namespaces_dropped.length
						? `dropped ${plural(r.namespaces_dropped.length, 'namespace')} (${r.namespaces_dropped.join(', ')})`
						: 'no namespaces dropped',
					`revoked ${plural(r.tuples_revoked, 'grant')}`,
					r.bucket_purged
						? `purged bucket ${r.bucket} — ${plural(r.objects_purged, 'object')} destroyed`
						: `bucket ${r.bucket} kept`,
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
				// The namespaces the refusal names as still held (`holds`), and the protection refusal, which
				// is the same 409 with a problem type of its own.
				const named = heldChildren(res);
				if (named.length > 0) bound = named;
				if (refusedAsProtected(res)) blockedByProtection = true;
			}
		} finally {
			busy = false;
		}
	}

	const OPTION = 'border-border flex flex-col gap-1.5 rounded-sm border px-2.5 py-2';
	const CHECK = 'text-foreground flex items-center gap-2';
</script>

<Dialog.Root bind:open {onOpenChange}>
	<Dialog.Content>
		{#if warehouse}
			<Dialog.Title>Delete warehouse {warehouse.id}</Dialog.Title>
			<Dialog.Description>
				Removes the warehouse’s entry in the catalog and the access grants on it. The bucket
				<code>{warehouse.bucket}</code> and everything in it survives unless you ask for the purge below.
			</Dialog.Description>

			<div class="text-muted-foreground flex flex-col gap-3 text-sm">
				{#if problem}
					<!-- VERBATIM. The catalog writes these to name the fix; paraphrasing loses the fix. -->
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

				{#if bound.length > 0}
					<section class={OPTION}>
						<label class={CHECK}>
							<Checkbox
								bind:checked={cascade}
								aria-label="Drop the warehouse’s namespaces (cascade)"
							/>
							<span
								>Also drop the {bound.length} namespace{bound.length === 1 ? '' : 's'} in this warehouse</span
							>
						</label>
						<ul class="text-foreground m-0 pl-[18px] font-mono" data-testid="cascade-namespaces">
							{#each bound as ns (ns)}
								<li>{ns}</li>
							{/each}
						</ul>
						<p class="m-0">
							Exactly these are dropped, one at a time. A namespace that still holds tables is
							refused on its own: empty it first.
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
						description={`Deletes every object in ${warehouse.bucket} and the bucket itself. This cannot be undone and no other step here touches bytes.`}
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
