<script lang="ts">
	// The editor of a table's properties, its description among them, and of each column's. The catalog merges what it is
	// sent and leaves an absent key as it was, so a removed key must be sent as null.
	import { Plus } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { Button } from '@ui-kit/core/button';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { Select } from '@ui-kit/core/select';
	import { Textarea } from '@ui-kit/core/textarea';
	import { untrack } from 'svelte';
	import { formInPanel } from '#lib/settings/open-forms.ts';
	import { writeFailed } from '#lib/write-failed.ts';
	import type { CatalogResult } from './catalog';
	import { setFieldMetadata, setTableProperties } from './remote/catalog.api';

	type Column = { name: string; metadata?: Record<string, string> };
	let {
		table,
		fields,
		tableMeta,
		mayWrite,
		mayClassify,
		onchange,
	}: {
		table: string;
		fields: Column[];
		tableMeta: Record<string, string>;
		/** Whether the reader may change the table's properties, and a column's outside `CLASSIFYING`. */
		mayWrite: boolean;
		/** Whether the reader may change a column's properties under `CLASSIFYING`. */
		mayClassify: boolean;
		onchange: () => void;
	} = $props();

	const DESCRIPTION = 'description';
	/** How the column keys that classify data begin. Such a key decides whether the catalog vends the table's bytes, so a
	 *  writer may not change it. */
	const CLASSIFYING = 'rask.';
	const SUBHEAD = 'mt-4 mb-1 text-sm first:mt-0';
	const FIELD = 'min-w-25 flex-[1_1_140px] font-mono';

	// Read once: `tableMeta` changes after each save, and taking it again would wipe what is being typed.
	const seed = untrack(() => ({ ...tableMeta }));
	let rows = $state<{ key: string; value: string }[]>(
		Object.entries(seed)
			.filter(([key]) => key !== DESCRIPTION)
			.map(([key, value]) => ({ key, value })),
	);
	let description = $state(seed[DESCRIPTION] ?? '');
	/** What the editor started with; a key that is gone from the rows is sent as null. */
	const seeded = { keys: Object.keys(seed), description: seed[DESCRIPTION] ?? '' };
	let busy = $state(false);
	let error = $state<string | null>(null);
	let savedMsg = $state<string | null>(null);

	const drafted = (): string => JSON.stringify([rows, description]);
	/** What the table's own properties were when they were last saved, or read. */
	let kept = $state(drafted());
	formInPanel({
		typed: () => drafted() !== kept || colKey.trim() !== '',
		busy: () => busy,
	});

	let selectedCol = $state('');
	let colKey = $state('');
	let colValue = $state('');

	const selectedField = $derived(fields.find((f) => f.name === selectedCol) ?? null);
	const colEntries = $derived(Object.entries(selectedField?.metadata ?? {}));

	const mayChange = (key: string): boolean =>
		key.startsWith(CLASSIFYING) ? mayClassify : mayWrite;

	const WRITER = 'that needs write access to it';
	const needs = (key: string): string =>
		key.startsWith(CLASSIFYING)
			? 'that needs the right to classify it, and to set a value the right to apply that value'
			: WRITER;

	async function run(
		fn: () => Promise<CatalogResult<unknown>>,
		rule: string,
		ok?: () => void,
	): Promise<void> {
		if (busy) return;
		busy = true;
		error = null;
		savedMsg = null;
		try {
			const res = await fn();
			if (res.ok) {
				ok?.();
				onchange();
			} else
				error = writeFailed(res, {
					act: 'change this table’s properties',
					maybe: 'the properties may have changed',
					rule,
				});
		} finally {
			busy = false;
		}
	}

	function saveTableProps(): void {
		// One request for the properties and the description, because each request makes a version of the table.
		const map: Record<string, string | null> = {};
		for (const r of rows) {
			const k = r.key.trim();
			if (k && k !== DESCRIPTION) map[k] = r.value;
		}
		for (const k of seeded.keys) {
			if (k !== DESCRIPTION && !(k in map)) map[k] = null;
		}
		const desc = description.trim();
		if (desc) map[DESCRIPTION] = description;
		else if (seeded.description) map[DESCRIPTION] = null;
		const sent = drafted();
		void run(
			() => setTableProperties({ table, metadata: map }),
			WRITER,
			() => {
				kept = sent;
				savedMsg = 'Saved.';
			},
		);
	}

	function setColKey(): void {
		const path = selectedCol;
		const key = colKey.trim();
		if (!path || !key) return;
		void run(
			() => setFieldMetadata({ table, path, metadata: { [key]: colValue } }),
			needs(key),
			() => {
				colKey = '';
				colValue = '';
			},
		);
	}

	function deleteColKey(key: string): void {
		const path = selectedCol;
		if (!path) return;
		void run(() => setFieldMetadata({ table, path, metadata: { [key]: null } }), needs(key));
	}
</script>

<section>
	{#if mayWrite}
		<h3 class={SUBHEAD}>Description</h3>
		<Field.Root
			label="Table description"
			description="What this table is. Stored as the reserved description property and shown under the table's name."
		>
			{#snippet children(control)}
				<Textarea
					{...control}
					class="resize-y text-sm leading-normal"
					bind:value={description}
					rows={3}
					placeholder="What this table holds, where it comes from, what to watch out for…"
				/>
			{/snippet}
		</Field.Root>

		<h3 class={SUBHEAD}>Table properties</h3>
		<p class="text-muted-foreground mb-2 text-sm">
			Key and value pairs on the table. Saving merges these keys; removing a row deletes its key.
		</p>
		<div class="flex flex-col gap-1.5">
			{#if rows.length > 0}
				<div class="text-muted-foreground flex gap-1.5 pr-7 text-xs" aria-hidden="true">
					<span class="flex-[1_1_140px]">Key</span><span class="flex-[1_1_140px]">Value</span>
				</div>
			{/if}
			{#each rows as row, i (i)}
				<div class="flex items-center gap-1.5">
					<Input class={FIELD} bind:value={row.key} aria-label="Property key {i + 1}" />
					<Input class={FIELD} bind:value={row.value} aria-label="Property value {i + 1}" />
					<Button
						variant="ghost"
						size="icon-xs"
						aria-label="Remove property {i + 1}"
						onclick={() => (rows = rows.filter((_, j) => j !== i))}>×</Button
					>
				</div>
			{/each}
		</div>
		<div class="mt-2 flex flex-wrap items-center gap-2">
			<Button variant="ghost" size="sm" onclick={() => (rows = [...rows, { key: '', value: '' }])}
				><Plus aria-hidden="true" /> Add a property</Button
			>
			<Button size="sm" disabled={busy} onclick={saveTableProps}>Save properties</Button>
			{#if savedMsg}
				<Alert.Root variant="success" size="sm" class="w-auto text-sm"
					><Alert.Title>{savedMsg}</Alert.Title></Alert.Root
				>
			{/if}
		</div>
	{/if}

	<h3 class={SUBHEAD}>Column properties</h3>
	<p class="text-muted-foreground mb-2 text-sm">
		Key and value pairs on one column, merged by key. Deleting one removes just that key.
		{#if !mayWrite}
			You may change the keys that begin with <code class="font-mono">{CLASSIFYING}</code>, which
			classify the column.
		{:else if !mayClassify}
			A key that begins with <code class="font-mono">{CLASSIFYING}</code> classifies the column, and changing
			it takes classifier access.
		{/if}
	</p>
	<Select
		bind:value={selectedCol}
		ariaLabel="Column for properties"
		placeholder="Pick a column"
		options={fields.map((f) => ({ value: f.name, label: f.name }))}
	/>
	{#if selectedCol}
		{#if colEntries.length > 0}
			<ul class="mt-1.5 flex flex-wrap gap-1.5" aria-label="Properties of column {selectedCol}">
				{#each colEntries as [k, v] (k)}
					<li>
						<Badge variant="outline" class="gap-1 pr-1 font-mono"
							>{k}={v}
							{#if mayChange(k)}<Button
									variant="ghost"
									size="icon-xs"
									class="size-4"
									aria-label="Delete column property {k}"
									disabled={busy}
									onclick={() => deleteColKey(k)}>×</Button
								>{/if}</Badge
						>
					</li>
				{/each}
			</ul>
		{:else}
			<p class="text-muted-foreground mt-1.5 text-sm">No properties on this column yet.</p>
		{/if}
		<div class="mt-1.5 flex items-end gap-1.5">
			<Field.Root label="Column property key" class="flex-[1_1_140px]">
				{#snippet children(control)}
					<Input {...control} class="font-mono" bind:value={colKey} />
				{/snippet}
			</Field.Root>
			<Field.Root label="Column property value" class="flex-[1_1_140px]">
				{#snippet children(control)}
					<Input {...control} class="font-mono" bind:value={colValue} />
				{/snippet}
			</Field.Root>
			<Button
				variant="secondary"
				disabled={busy || colKey.trim() === '' || !mayChange(colKey.trim())}
				onclick={setColKey}>Set</Button
			>
		</div>
	{/if}

	{#if error}
		<Alert.Root live="assertive" variant="destructive" size="sm" class="mt-2 text-sm"
			><Alert.Title>{error}</Alert.Title></Alert.Root
		>
	{/if}
</section>
