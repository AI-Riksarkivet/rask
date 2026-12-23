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
	import { childId, DELIMITER } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { missingFieldsHint } from '#lib/form-hint.ts';
	import { unlessBusy } from '#lib/unless-busy.ts';
	import { writeFailed } from '#lib/write-failed.ts';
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
				onresult({ tone: 'ok', text: `Created ${catalogPath(childId(warehouse, name))}.` });
				draft = { warehouse, name: '' };
				onclose();
				await onchanged();
			} else
				failure = writeFailed(res, {
					act: `create a namespace in ${warehouse}`,
					maybe: 'the namespace may have been created',
					rule: 'that needs the right to create namespaces in it',
					taken: `${warehouse} already has a namespace of that name.`,
				});
		} finally {
			busy = false;
		}
	}
</script>

<Dialog.Root
	bind:open={
		() => open,
		unlessBusy(
			() => busy,
			(next) => {
				if (!next) onclose();
			},
		)
	}
>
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
			<Field.Root label="Warehouse">
				{#snippet children({ id })}
					<Select
						{id}
						bind:value={draft.warehouse}
						ariaLabel="Warehouse"
						placeholder="Choose a warehouse"
						options={warehouses.map((w) => ({ value: w, label: w }))}
					/>
				{/snippet}
			</Field.Root>
			<Field.Root label="Name" error={nameError}>
				{#snippet children(control)}
					<Input {...control} bind:value={draft.name} placeholder="bronze" />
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
				<Button variant="ghost" type="button" disabled={busy} onclick={onclose}>Cancel</Button>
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
