<script lang="ts" module>
	/** What the namespaces page says about the last write it sent: its banner. */
	export type Banner = { tone: 'ok' | 'fail'; text: string };
</script>

<script lang="ts">
	// The namespaces page's create: a namespace directly under a warehouse, named `<warehouse>$<name>`,
	// through the spec's CreateNamespace (`createWarehouseNamespace`). Mounted with the page and shown
	// as a dialog from its header's button, so the draft survives closing it; a create that succeeded
	// goes up to the page's notice, which the drop shares, and one that failed is said in the dialog.
	import { Button } from '@riksarkivet/ui/button';
	import { Input } from '@riksarkivet/ui/input';
	import { Select } from '@riksarkivet/ui/select';
	import { Dialog } from '@riksarkivet/ui/dialog';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Field from '@riksarkivet/ui/field';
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
		/** The dialog closes: Escape, a click outside it, Cancel, or a create that succeeded. */
		onclose: () => void;
		/** The warehouses the root listing answered, to create in. */
		warehouses: readonly string[];
		/** One write at a time on the page: the drop and the create share it. */
		busy: boolean;
		onresult: (banner: Banner | null) => void;
		/** Read the lists again: the write changed them. */
		onchanged: () => Promise<void>;
	} = $props();

	let draft = $state({ warehouse: '', name: '' });
	/** Why the create failed, said in the dialog; cleared by the next try. */
	let failure = $state<string | null>(null);
	/** A name holding the delimiter is no name of its own: said on the name's field. */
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

<!-- A dialog, so Escape is handled once and the focus goes back to the button that opened it. -->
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
			<!-- The design system's Select takes no id for a Field's label to name, so it carries its own
			     name and the word above it is shown, not wired. -->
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
