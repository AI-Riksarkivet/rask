<script lang="ts">
	// #74 tail / #78 — table + per-column property editor. BOTH levels speak the same dialect: the write
	// MERGES by key and a `null` value DELETES one (schema_metadata/update at the table level,
	// update_field_metadata per column). So a removed row must be SENT as null — omitting it would leave
	// the key on the table while reporting "Saved." Both are writer-gated at the catalog, which they
	// reach with the signed-in user's bearer.
	//
	// `description` is RESERVED: it is the table's own prose, rendered on the detail header, so it gets a
	// dedicated multi-line field here and is filtered out of the raw key/value grid. One editor, one write.
	import * as Alert from '@riksarkivet/ui/alert';
	import { Badge } from '@riksarkivet/ui/badge';
	import { Button } from '@riksarkivet/ui/button';
	import * as Field from '@riksarkivet/ui/field';
	import { Input } from '@riksarkivet/ui/input';
	import { Select } from '@riksarkivet/ui/select';
	import { Textarea } from '@riksarkivet/ui/textarea';
	import { untrack } from 'svelte';
	import type { CatalogResult } from './catalog';
	import { setFieldMetadata, setTableProperties } from './remote/catalog.api';

	type Column = { name: string; metadata?: Record<string, string> };
	let {
		table,
		fields,
		tableMeta,
		onchange,
	}: {
		table: string;
		fields: Column[];
		tableMeta: Record<string, string>;
		onchange: () => void;
	} = $props();

	const DESCRIPTION = 'description';
	/** A sub-heading: a label, at the design system's label size. */
	const SUBHEAD = 'text-muted-foreground mt-4 mb-1 text-xs tracking-wider uppercase first:mt-0';
	/** A key or value field: dense, and sharing its row with its sibling. */
	const FIELD = 'h-7 min-w-25 flex-[1_1_140px] font-mono text-[0.8125rem]';

	// Seeded ONCE, from the metadata the component mounts with. A post-save reload changes `tableMeta` but
	// not the table, and must not reseed: that would wipe the "Saved." confirmation and any in-progress
	// edits. The parent mounts this under `{#key table}`, so a navigation remounts it and the fresh
	// instance seeds from the new table's metadata.
	const seed = untrack(() => ({ ...tableMeta }));
	let rows = $state<{ key: string; value: string }[]>(
		Object.entries(seed)
			.filter(([key]) => key !== DESCRIPTION)
			.map(([key, value]) => ({ key, value })),
	);
	let description = $state(seed[DESCRIPTION] ?? '');
	/** The keys the editor was seeded with — a seeded key that is gone at save time is a DELETE, and the
	 *  only way to say so on the wire is an explicit null. Without this snapshot removal is unexpressible. */
	const seeded = { keys: Object.keys(seed), description: seed[DESCRIPTION] ?? '' };
	let busy = $state(false);
	let error = $state<string | null>(null);
	let savedMsg = $state<string | null>(null);

	// Per-column properties.
	let selectedCol = $state('');
	let colKey = $state('');
	let colValue = $state('');

	const selectedField = $derived(fields.find((f) => f.name === selectedCol) ?? null);
	const colEntries = $derived(Object.entries(selectedField?.metadata ?? {}));

	function fail(status: number, detail: string): void {
		if (status === 401) error = 'Sign in to edit properties.';
		else if (status === 403)
			error = 'Denied: editing properties needs writer access (can_write_data).';
		else error = detail;
	}

	async function run(fn: () => Promise<CatalogResult<unknown>>, ok?: () => void): Promise<void> {
		if (busy) return;
		busy = true;
		error = null;
		savedMsg = null;
		try {
			const res = await fn();
			if (res.ok) {
				ok?.();
				onchange();
			} else fail(res.status, res.detail);
		} finally {
			busy = false;
		}
	}

	function saveTableProps(): void {
		// The write MERGES, so this is the set of CHANGES: every live row upserts, every seeded key that is
		// no longer here is sent as null to delete it. Blank keys dropped; the last occurrence of a
		// duplicated key wins. The description rides the SAME post — a second call would be a second Lance
		// version for one edit — and is applied last, so the dedicated field wins over a hand-typed row.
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
		run(
			() => setTableProperties({ table, metadata: map }),
			() => (savedMsg = 'Saved.'),
		);
	}

	function setColKey(): void {
		const path = selectedCol;
		const key = colKey.trim();
		if (!path || !key) return;
		run(
			() => setFieldMetadata({ table, path, metadata: { [key]: colValue } }),
			() => {
				colKey = '';
				colValue = '';
			},
		);
	}

	function deleteColKey(key: string): void {
		if (!selectedCol) return;
		run(() => setFieldMetadata({ table, path: selectedCol, metadata: { [key]: null } }));
	}
</script>

<!-- Shown in the Settings panel, whose title names it; its three parts keep their sub-headings. -->
<section>
	<h3 class={SUBHEAD}>Description</h3>
	<Field.Root
		label="Table description"
		description="What this table is. Stored as the reserved description property and shown under the table's name."
	>
		{#snippet children(control)}
			<Textarea
				{...control}
				class="resize-y text-[0.8125rem] leading-normal"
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
			>+ add row</Button
		>
		<Button size="sm" disabled={busy} onclick={saveTableProps}>Save properties</Button>
		{#if savedMsg}
			<Alert.Root variant="success" size="sm" class="w-auto text-[0.8125rem]"
				><Alert.Title>{savedMsg}</Alert.Title></Alert.Root
			>
		{/if}
	</div>

	<h3 class={SUBHEAD}>Column properties</h3>
	<p class="text-muted-foreground mb-2 text-sm">
		Key and value pairs on one column, merged by key. Deleting one removes just that key.
	</p>
	<Select
		bind:value={selectedCol}
		ariaLabel="Column for properties"
		placeholder="pick a column"
		options={fields.map((f) => ({ value: f.name, label: f.name }))}
	/>
	{#if selectedCol}
		{#if colEntries.length > 0}
			<ul class="mt-1.5 flex flex-wrap gap-1.5" aria-label="Properties of column {selectedCol}">
				{#each colEntries as [k, v] (k)}
					<li>
						<Badge variant="outline" class="gap-1 pr-1 font-mono normal-case tracking-normal"
							>{k}={v}
							<Button
								variant="ghost"
								size="icon-xs"
								class="size-4"
								aria-label="Delete column property {k}"
								disabled={busy}
								onclick={() => deleteColKey(k)}>×</Button
							></Badge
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
					<Input {...control} class="h-7 font-mono text-[0.8125rem]" bind:value={colKey} />
				{/snippet}
			</Field.Root>
			<Field.Root label="Column property value" class="flex-[1_1_140px]">
				{#snippet children(control)}
					<Input {...control} class="h-7 font-mono text-[0.8125rem]" bind:value={colValue} />
				{/snippet}
			</Field.Root>
			<Button size="sm" disabled={busy || !colKey.trim()} onclick={setColKey}>Set</Button>
		</div>
	{/if}

	{#if error}
		<Alert.Root live="assertive" variant="destructive" size="sm" class="mt-2 text-[0.8125rem]"
			><Alert.Title>{error}</Alert.Title></Alert.Root
		>
	{/if}
</section>
