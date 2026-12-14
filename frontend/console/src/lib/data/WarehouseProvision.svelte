<script lang="ts">
	// A project's Provision form: a warehouse under the project open, its bucket defaulting to its id. Project-admin gated by the catalog (can_create_warehouse); the outcome goes up to the page's
	// banner, and one write at a time runs on the page, so it shares the lifecycle actions' busy flag.
	import { Button } from '@riksarkivet/ui/button';
	import { Input } from '@riksarkivet/ui/input';
	import * as Field from '@riksarkivet/ui/field';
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
		/** The project the warehouse is provisioned under: the one whose page holds the form. */
		project: string;
		busy: boolean;
		/** A write is going out: the last outcome no longer describes the page. */
		onstart: () => void;
		/** The catalog provisioned it; the page says so and reads its list again. */
		onprovisioned: (warehouse: Warehouse) => Promise<void>;
		onfailed: (status: number, detail: string) => void;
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
			} else onfailed(res.status, res.detail);
		} finally {
			busy = false;
		}
	}

	const FIELD = 'w-44 font-mono';
</script>

<section aria-labelledby="provision-heading">
	<h2
		id="provision-heading"
		class="text-muted-foreground mt-5 mb-2 text-xs tracking-[0.06em] uppercase"
	>
		Provision
	</h2>
	<form
		class="flex flex-wrap items-start gap-3"
		onsubmit={(e) => {
			e.preventDefault();
			void provision();
		}}
	>
		<Field.Root label="Warehouse id">
			{#snippet children(control)}
				<Input {...control} class={FIELD} bind:value={draft.id} placeholder="acme-wh" />
			{/snippet}
		</Field.Root>
		<Field.Root label="Bucket" description="Defaults to the id.">
			{#snippet children(control)}
				<Input {...control} class={FIELD} bind:value={draft.bucket} placeholder="acme-bucket" />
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
