<script lang="ts" module>
	import type { PreviewColumn } from './preview-columns.ts';

	export type OpenedFile = {
		column: PreviewColumn;
		/** Counted from 0. */
		row: number;
	};
</script>

<script lang="ts">
	// The file of one cell in a window of its own, from which the reader goes on to the next one of its column.
	import { ChevronLeft, ChevronRight, Download, X } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import { Dialog } from '@ui-kit/core/dialog';
	import { cn, formatBytes } from '@ui-kit/core/utils';
	import { lastOf } from '#lib/last-of.svelte.ts';
	import FileView from './FileView.svelte';
	import { save } from './object-url.ts';
	import type PictureStage from './PictureStage.svelte';

	let {
		opened = $bindable(),
		table,
		cellOf,
	}: {
		/** `null` while the window is closed. */
		opened: OpenedFile | null;
		/** The table's own name, which a saved file begins with. */
		table: string;
		/** A file's cell, where the focus goes when the window closes. */
		cellOf: (opened: OpenedFile) => HTMLElement | null;
	} = $props();

	const held = lastOf(() => opened);
	const shown = $derived(held());
	const files = $derived(shown?.column.files ?? []);
	const file = $derived(shown === null ? null : (files[shown.row] ?? null));
	const about = $derived(shown === null ? '' : `${shown.column.field.name}, row ${shown.row + 1}`);

	const before = $derived(
		files.findLastIndex((held, row) => held !== null && row < (shown?.row ?? 0)),
	);
	const after = $derived(files.findIndex((held, row) => held !== null && row > (shown?.row ?? 0)));

	const kind = lastOf(() => file?.kind ?? null);
	/** Whether there is something to look at. It keeps the last known kind, so the window stays as it is on the way to the next file. */
	const large = $derived(kind()?.shows !== 'sound' && kind()?.shows !== null);

	let measured = $state.raw<{ row: number; words: string } | null>(null);
	let stage = $state<PictureStage>();

	const facts = $derived(
		[
			file?.kind?.name,
			file?.size == null ? undefined : formatBytes(file.size),
			measured !== null && measured.row === shown?.row ? measured.words : undefined,
		].filter((fact) => fact !== undefined && fact !== ''),
	);

	function turnTo(row: number): void {
		if (row >= 0 && shown !== null) opened = { ...shown, row };
	}

	async function saveIt(): Promise<void> {
		if (file === null || shown === null) return;
		const { column, row } = shown;
		const wanted = file;
		await wanted.readOn();
		if (wanted.blob === null) return;
		const ending = wanted.kind?.extension ? `.${wanted.kind.extension}` : '';
		save(wanted.blob, `${table}-${column.field.name}-${row + 1}${ending}`);
	}

	function onkeydown(event: KeyboardEvent): void {
		// A film's own controls have uses for the same keys.
		if (event.target instanceof HTMLMediaElement || event.altKey || event.ctrlKey || event.metaKey)
			return;
		if (stage?.press(event.key)) event.preventDefault();
		else if (event.key === 'ArrowLeft') turnTo(before);
		else if (event.key === 'ArrowRight') turnTo(after);
	}
</script>

<Dialog.Root
	bind:open={
		() => opened !== null,
		(open) => {
			if (!open) opened = null;
		}
	}
>
	<Dialog.Content
		class={cn(
			'gap-4 p-5',
			large
				? 'h-[calc(100vh-4rem)] w-[calc(100vw-4rem)] max-w-6xl grid-rows-[auto_minmax(0,1fr)]'
				: 'max-w-2xl grid-rows-[auto_minmax(9rem,auto)]',
		)}
		data-testid="file-window"
		{onkeydown}
		onCloseAutoFocus={(event) => {
			if (shown === null) return;
			// Not the cell that was pressed: the reader may have gone on to another file, on another page of the rows.
			event.preventDefault();
			cellOf(shown)?.focus();
		}}
	>
		<div class="flex items-start gap-2">
			<div class="mr-auto min-w-0">
				<Dialog.Title class="truncate">{about}</Dialog.Title>
				<Dialog.Description class="tabular-nums" data-testid="file-facts"
					>{facts.join(' · ')}</Dialog.Description
				>
			</div>
			<Button
				variant="secondary"
				size="sm"
				disabled={file?.kind == null || file.reading}
				onclick={() => void saveIt()}><Download aria-hidden="true" /> Save</Button
			>
			<Button
				variant="ghost"
				size="icon-sm"
				aria-label="The file before"
				disabled={before < 0}
				onclick={() => turnTo(before)}><ChevronLeft aria-hidden="true" /></Button
			>
			<Button
				variant="ghost"
				size="icon-sm"
				aria-label="The next file"
				disabled={after < 0}
				onclick={() => turnTo(after)}><ChevronRight aria-hidden="true" /></Button
			>
			<Button variant="ghost" size="icon-sm" aria-label="Close" onclick={() => (opened = null)}
				><X aria-hidden="true" /></Button
			>
		</div>
		{#if file !== null && shown !== null}
			{#key file}
				<FileView
					{file}
					{about}
					bind:stage
					onmeasured={(words) => (measured = { row: shown.row, words })}
				/>
			{/key}
		{/if}
	</Dialog.Content>
</Dialog.Root>
