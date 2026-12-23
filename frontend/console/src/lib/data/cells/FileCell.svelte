<script lang="ts" module>
	import type { CellFile } from './cell-file.svelte.ts';

	const files = new WeakMap<Element, CellFile>();
	let watcher: IntersectionObserver | undefined;

	/** Reads each file as its cell comes on the screen. One observer has every cell, since it tells of them from the top
	 *  down, and a browser tells of many observers in any order. */
	const watch = (): IntersectionObserver =>
		(watcher ??= new IntersectionObserver((seen) => {
			for (const { target, isIntersecting } of seen) {
				if (isIntersecting) files.get(target)?.look();
				else files.get(target)?.lookAway();
			}
		}));
</script>

<script lang="ts">
	// A file in a cell of the preview: its picture where it is one, and what it is and how large. It is read once the cell is
	// on the screen.
	import { File as FileIcon, Image, Play, TriangleAlert } from '@lucide/svelte';
	import { Skeleton } from '@ui-kit/core/skeleton';
	import { formatBytes } from '@ui-kit/core/utils';
	import type { Attachment } from 'svelte/attachments';
	import { showing } from './object-url.ts';

	let {
		id,
		file,
		about,
		onopen,
	}: {
		/** Where the focus comes back to. */
		id: string;
		file: CellFile;
		/** Its column and its row, for a screen reader. */
		about: string;
		onopen: () => void;
	} = $props();

	/** One that the browser could not draw. */
	let broken = $state.raw<CellFile | null>(null);

	const picture = $derived(file.kind?.shows === 'picture' && broken !== file ? file.blob : null);
	const name = $derived.by(() => {
		if (file.failure !== null) return 'Not read';
		if (file.size === 0) return 'Empty file';
		return file.kind?.name ?? null;
	});

	$effect(() => file.hold());

	const onScreen: Attachment = (element) => {
		files.set(element, file);
		watch().observe(element);
		return () => {
			watch().unobserve(element);
		};
	};
</script>

<button
	{id}
	type="button"
	class="hover:bg-accent focus-visible:outline-ring -m-1 flex w-48 items-center gap-2.5 rounded-lg p-1 text-left focus-visible:outline-2"
	data-testid="file-cell"
	{@attach onScreen}
	onclick={onopen}
>
	<span
		class="bg-muted text-muted-foreground grid h-12 w-16 shrink-0 place-items-center overflow-hidden rounded-xs"
	>
		{#if picture !== null}
			<img
				alt=""
				class="size-full object-cover"
				{@attach showing(picture)}
				onerror={() => (broken = file)}
			/>
		{:else if file.failure !== null}
			<TriangleAlert aria-hidden="true" class="text-warning size-4" />
		{:else if file.kind?.shows === 'sound' || file.kind?.shows === 'film'}
			<Play aria-hidden="true" class="size-4" />
		{:else if file.kind?.shows === 'picture'}
			<Image aria-hidden="true" class="size-4" />
		{:else if file.kind !== null || file.size === 0}
			<FileIcon aria-hidden="true" class="size-4" />
		{/if}
	</span>
	<span class="flex min-w-0 flex-col">
		<span class="sr-only">Open {about}:</span>
		{#if name === null}
			<Skeleton class="my-1 h-3 w-20" aria-hidden="true" /><span class="sr-only">Reading</span>
		{:else}
			<span class="truncate text-sm">{name}</span>
		{/if}
		{#if file.size !== null}
			<span class="text-muted-foreground text-xs tabular-nums">{formatBytes(file.size)}</span>
		{/if}
	</span>
</button>
