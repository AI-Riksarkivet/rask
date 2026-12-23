<script lang="ts">
	// The form that provisions a warehouse in a project; its bucket defaults to its id. Needs `can_create_warehouse`.
	import { Button } from '@ui-kit/core/button';
	import { Input } from '@ui-kit/core/input';
	import * as Field from '@ui-kit/core/field';
	import type { ApiFailure } from '#lib/api/client.ts';
	import { missingFieldsHint } from '#lib/form-hint.ts';
	import type { Warehouse } from './catalog';
	import { createWarehouse } from './remote/warehouses.api';

	let {
		project,
		busy = $bindable(),
		onstart,
		onprovisioned,
		onfailed,
	}: {
		project: string;
		/** Shared with the page's other actions, so that it sends one write at a time. */
		busy: boolean;
		/** Before the write goes out; the caller clears the last outcome. */
		onstart: () => void;
		/** The caller must say so and read its list again. */
		onprovisioned: (warehouse: Warehouse) => Promise<void>;
		onfailed: (failure: ApiFailure) => void;
	} = $props();

	let draft = $state({ id: '', bucket: '' });
	const hint = $derived(missingFieldsHint('Provisioning', [['a warehouse id', draft.id]]));

	async function provision(): Promise<void> {
		if (busy || !draft.id.trim()) return;
		busy = true;
		onstart();
		try {
			const res = await createWarehouse({
				id: draft.id.trim(),
				project,
				bucket: draft.bucket.trim() || null,
			});
			if (res.ok) {
				draft = { id: '', bucket: '' };
				await onprovisioned(res.data);
			} else onfailed(res);
		} finally {
			busy = false;
		}
	}
</script>

<section aria-labelledby="provision-heading">
	<h2 id="provision-heading" class="mt-5 mb-2 text-base">Provision</h2>
	<form
		class="flex flex-wrap items-start gap-3"
		onsubmit={(e) => {
			e.preventDefault();
			void provision();
		}}
	>
		<Field.Root label="Warehouse id">
			{#snippet children(control)}
				<Input {...control} class="w-44" bind:value={draft.id} placeholder="acme-wh" />
			{/snippet}
		</Field.Root>
		<Field.Root label="Bucket" description="Defaults to the id.">
			{#snippet children(control)}
				<Input {...control} class="w-44" bind:value={draft.bucket} placeholder="acme-bucket" />
			{/snippet}
		</Field.Root>
		<Button
			type="submit"
			class="mt-5"
			disabled={busy || hint !== null}
			aria-describedby={hint ? 'provision-hint' : undefined}
		>
			Provision
		</Button>
	</form>
	{#if hint}<p class="text-muted-foreground text-sm" id="provision-hint">{hint}</p>{/if}
</section>
