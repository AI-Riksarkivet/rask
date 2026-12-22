<script lang="ts" module>
	/** The outcome of the namespaces page's last write. */
	export type Banner = { tone: 'ok' | 'fail'; text: string };
</script>

<script lang="ts">
	// The dialog that creates a namespace directly under a warehouse. Keep it mounted while it is closed, so that what
	// was typed is kept.
	import { Button } from '@ui-kit/core/button';
	import { Input } from '@ui-kit/core/input';
	import { Select } from '@ui-kit/core/select';
	import { Dialog } from '@ui-kit/core/dialog';
	import * as Alert from '@ui-kit/core/alert';
	import * as Field from '@ui-kit/core/field';
	import { DELIMITER } from '#lib/api/identifiers.ts';
	import { missingFieldsHint } from '#lib/form-hint.ts';
	import { createWarehouseNamespace } from './remote/warehouses.api';

	let {
		open,
		onclose,
		warehouses,
		busy = $bindable(),
		onresult,
		onchanged,
	}: {
		open: boolean;
		onclose: () => void;
		/** The choices to create in. */
		warehouses: readonly string[];
		/** Shared with the drop, so that the page sends one write at a time. */
		busy: boolean;
		onresult: (banner: Banner | null) => void;
		/** After a create; the caller must read its lists again. */
		onchanged: () => Promise<void>;
	} = $props();

	let draft = $state({ warehouse: '', name: '' });
	let failure = $state<string | null>(null);
	const nameError = $derived(
		draft.name.includes(DELIMITER)
			? `A name holds no ${DELIMITER}: this creates a namespace directly under the warehouse.`
			: '',
	);
	const hint = $derived(
		nameError ||
			missingFieldsHint('Creating', [
				['a warehouse', draft.warehouse],
				['a name', draft.name.trim()],
			]),
	);

	async function create(): Promise<void> {
		const warehouse = draft.warehouse;
		const name = draft.name.trim();
		if (busy || hint !== null) return;
		busy = true;
		onresult(null);
		failure = null;
		try {
			const res = await createWarehouseNamespace({ warehouse, name });
			if (res.ok) {
				onresult({ tone: 'ok', text: `namespace ${warehouse}${DELIMITER}${name} created` });
				draft = { warehouse, name: '' };
				onclose();
				await onchanged();
			} else if (res.status === 401) failure = 'Sign in to create a namespace.';
			else if (res.status === 403)
				failure = `Denied: creating a namespace in ${warehouse} needs write access there (can_create_namespace). ${res.detail}`;
			else if (res.status === 0)
				failure =
					'Not confirmed: the catalog did not answer, so the namespace may have been created.';
			else failure = res.detail;
		} finally {
			busy = false;
		}
	}
</script>

<Dialog.Root {open} onOpenChange={(next) => !next && onclose()}>
	<Dialog.Content>
		<Dialog.Title>New namespace</Dialog.Title>
		<Dialog.Description
			>A namespace directly under one of this project’s warehouses.</Dialog.Description
		>
		<form
			id="create-namespace"
			class="flex flex-col gap-4"
			aria-label="Create namespace"
			onsubmit={(e) => {
				e.preventDefault();
				void create();
			}}
		>
			<!-- `Select` takes no id that a label could name, so `ariaLabel` names it. -->
			<div class="flex flex-col gap-1.5">
				<span class="text-foreground text-xs" aria-hidden="true">Warehouse</span>
				<Select
					bind:value={draft.warehouse}
					ariaLabel="Warehouse"
					placeholder="Choose a warehouse"
					options={warehouses.map((w) => ({ value: w, label: w }))}
				/>
			</div>
			<Field.Root label="Name" error={nameError}>
				{#snippet children(control)}
					<Input {...control} class="font-mono" bind:value={draft.name} placeholder="bronze" />
				{/snippet}
			</Field.Root>
			{#if failure}
				<Alert.Root live="assertive" variant="destructive" size="sm" class="text-sm"
					><Alert.Title>{failure}</Alert.Title></Alert.Root
				>
			{/if}
			<div class="flex flex-wrap items-center justify-end gap-2">
				{#if hint && !nameError}<p
						class="text-muted-foreground m-0 mr-auto text-sm"
						id="create-hint"
					>
						{hint}
					</p>{/if}
				<Button variant="ghost" type="button" onclick={onclose}>Cancel</Button>
				<Button
					type="submit"
					disabled={busy || hint !== null}
					aria-describedby={hint && !nameError ? 'create-hint' : undefined}
				>
					Create
				</Button>
			</div>
		</form>
	</Dialog.Content>
</Dialog.Root>
