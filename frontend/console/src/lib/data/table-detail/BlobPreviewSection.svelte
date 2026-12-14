<script lang="ts">
	// #64 blob preview — one blob cell's bytes (GET /blobs?column=&row=), reader-gated can_read_data at
	// the catalog. Fetched with the person's bearer and shown from a blob URL: an `<img src>` cannot
	// carry a bearer. Only offered for binary/blob-typed columns, which this section derives from the
	// schema itself.
	//
	// Split out of TableDetail.svelte (#98). Mounted under the parent's `{#key table}`, so the
	// instance never survives a navigation.
	import * as Alert from '@riksarkivet/ui/alert';
	import { Button } from '@riksarkivet/ui/button';
	import * as Empty from '@riksarkivet/ui/empty';
	import * as Field from '@riksarkivet/ui/field';
	import { Input } from '@riksarkivet/ui/input';
	import { Select } from '@riksarkivet/ui/select';
	import { requestBinary } from '#lib/http.ts';
	import { CATALOG_API } from '#lib/upstreams.ts';
	import { typeName, type SchemaField } from './type-name';

	let { table, fields }: { table: string; fields: SchemaField[] } = $props();

	// Columns whose type is binary/blob — the ones the blob preview can read a cell from.
	const blobColumns = $derived(
		fields
			.filter((f) => /binary|blob/i.test(typeName(f.type)))
			.map((f) => f.name)
			.filter((n): n is string => !!n),
	);

	let blobCol = $state('');
	let blobRow = $state<number | null>(null);
	let blobSrc = $state<string | null>(null);
	let blobFailed = $state(false);
	let blobError = $state<string | null>(null);

	async function previewBlob(): Promise<void> {
		if (!blobCol || blobRow == null) return;
		blobFailed = false;
		blobError = null;
		const res = await requestBinary(
			CATALOG_API,
			`management/v1/table/${encodeURIComponent(table)}/blobs?column=${encodeURIComponent(blobCol)}&row=${blobRow}`,
		);
		blobSrc = null;
		if (!res.ok) {
			blobError = `${res.status || 'offline'}: ${res.detail}`;
			return;
		}
		blobSrc = URL.createObjectURL(new Blob([res.data]));
	}

	// An object URL holds its bytes until revoked: each one is released when the next replaces it, and
	// the last when the section unmounts.
	$effect(() => {
		const src = blobSrc;
		if (!src) return;
		return () => URL.revokeObjectURL(src);
	});
</script>

<section class="mb-5" aria-labelledby="blob-heading">
	<h2
		id="blob-heading"
		class="text-muted-foreground mb-2 text-[0.8125rem] tracking-wider uppercase"
	>
		Blob preview
	</h2>
	{#if blobColumns.length === 0}
		<Empty.Root size="sm" align="start" class="py-0">
			<Empty.Description class="group-data-[size=sm]/empty:text-sm"
				>No blob columns on this table.</Empty.Description
			>
		</Empty.Root>
	{:else}
		<div class="mb-1.5 flex flex-wrap items-end gap-1.5">
			<Select
				bind:value={blobCol}
				ariaLabel="Blob column"
				placeholder="column…"
				options={blobColumns.map((c) => ({ value: c, label: c }))}
			/>
			<Field.Root label="Row number">
				{#snippet children(control)}
					<Input
						{...control}
						class="h-7 w-38 font-mono text-[0.8125rem]"
						type="number"
						min="0"
						bind:value={blobRow}
					/>
				{/snippet}
			</Field.Root>
			<Button size="sm" disabled={!blobCol || blobRow == null} onclick={previewBlob}>Preview</Button
			>
		</div>
		{#if blobError}
			<Alert.Root live="assertive" variant="destructive" size="sm" class="text-[0.8125rem]">
				<Alert.Title>Blob unavailable — {blobError}</Alert.Title>
			</Alert.Root>
		{/if}
		{#if blobSrc}
			{#if blobFailed}
				<p class="text-muted-foreground text-sm">
					<!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- a blob: URL, not a route -->
					Not an inline-previewable image — <a href={blobSrc} download>save the blob</a>.
				</p>
			{:else}
				<img
					class="border-border mt-2.5 block max-h-80 max-w-full border"
					src={blobSrc}
					alt="blob preview"
					onerror={() => (blobFailed = true)}
				/>
			{/if}
		{/if}
	{/if}
</section>
