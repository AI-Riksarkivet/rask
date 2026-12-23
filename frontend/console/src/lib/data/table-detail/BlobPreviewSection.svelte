<script lang="ts">
	// Shows one cell of a binary column as an image. The bytes are fetched, because an `<img src>` cannot carry the
	// bearer.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { Select } from '@ui-kit/core/select';
	import { requestBinary } from '#lib/api/client.ts';
	import { CATALOG_API } from '#lib/upstreams.ts';
	import { holdsFiles, type SchemaField } from './type-name';
	import NothingHere from '#lib/NothingHere.svelte';

	let { table, fields }: { table: string; fields: SchemaField[] } = $props();

	const blobColumns = $derived(
		fields
			.filter(holdsFiles)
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

	// An object URL holds its bytes in memory until it is revoked.
	$effect(() => {
		const src = blobSrc;
		if (!src) return;
		return () => URL.revokeObjectURL(src);
	});
</script>

<section class="mb-5" aria-labelledby="blob-heading">
	<h2 id="blob-heading" class="mb-2 text-base">Blob preview</h2>
	{#if blobColumns.length === 0}
		<NothingHere>No blob columns on this table.</NothingHere>
	{:else}
		<div class="mb-1.5 flex flex-wrap items-end gap-1.5">
			<Select
				bind:value={blobCol}
				ariaLabel="Blob column"
				placeholder="Pick a column"
				options={blobColumns.map((c) => ({ value: c, label: c }))}
			/>
			<Field.Root label="Row number">
				{#snippet children(control)}
					<Input {...control} class="w-38" type="number" min="0" bind:value={blobRow} />
				{/snippet}
			</Field.Root>
			<Button variant="secondary" disabled={!blobCol || blobRow == null} onclick={previewBlob}
				>Preview</Button
			>
		</div>
		{#if blobError}
			<Alert.Root live="assertive" variant="destructive" size="sm" class="text-sm">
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
					class="mt-2.5 block max-h-80 max-w-full rounded-lg border"
					src={blobSrc}
					alt="blob preview"
					onerror={() => (blobFailed = true)}
				/>
			{/if}
		{/if}
	{/if}
</section>
