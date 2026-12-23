<script lang="ts">
	// One file, opened. What can be shown is read to its end by itself, unless it is large.
	import { Button } from '@ui-kit/core/button';
	import { File as FileIcon } from '@lucide/svelte';
	import { Progress } from '@ui-kit/core/progress';
	import { Spinner } from '@ui-kit/core/spinner';
	import { formatBytes } from '@ui-kit/core/utils';
	import { untrack } from 'svelte';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import type { CellFile } from './cell-file.svelte.ts';
	import { showing } from './object-url.ts';
	import PictureStage from './PictureStage.svelte';

	let {
		file,
		about,
		stage = $bindable(),
		onmeasured,
	}: {
		file: CellFile;
		/** Its column and its row. */
		about: string;
		/** Set while a picture is shown. */
		stage: PictureStage | undefined;
		/** Its size on the screen and how long it runs, in words. */
		onmeasured: (measures: string) => void;
	} = $props();

	/** A larger file is read only when the reader says so. */
	const ASK_BYTES = 50 * 1024 * 1024;

	/** Whether the browser could not show it. */
	let broken = $state(false);

	const shows = $derived(broken ? null : (file.kind?.shows ?? null));
	const size = $derived(formatBytes(file.size));

	$effect(() => {
		const held = file;
		const letGo = held.hold();
		// It reads what the read then changes, and running this again would throw the file away and ask for it anew.
		untrack(() => held.look());
		return () => {
			held.putBack();
			letGo();
		};
	});
	$effect(() => {
		if (shows !== null && (file.size ?? 0) <= ASK_BYTES) untrack(() => void file.readOn());
	});

	const NOUN = { picture: 'picture', sound: 'recording', film: 'film' } as const;

	function played(event: Event): void {
		const media = event.currentTarget as HTMLMediaElement;
		const seconds = Math.round(media.duration);
		const runs = Number.isFinite(seconds)
			? `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`
			: '';
		const frame =
			media instanceof HTMLVideoElement && media.videoWidth > 0
				? `${media.videoWidth} × ${media.videoHeight}`
				: '';
		onmeasured([frame, runs].filter((said) => said !== '').join(' · '));
	}
</script>

{#snippet said(text: string)}
	<div class="text-muted-foreground flex flex-col items-center gap-3 text-center text-sm">
		<FileIcon aria-hidden="true" class="size-8" />
		<p class="max-w-prose">{text}</p>
	</div>
{/snippet}

{#if file.blob !== null && shows === 'picture'}
	<PictureStage
		bind:this={stage}
		blob={file.blob}
		alt="The picture of {about}"
		onmeasured={({ w, h }) => onmeasured(`${w} × ${h}`)}
		onbroken={() => (broken = true)}
	/>
{:else}
	<div class="grid min-h-0 place-items-center overflow-auto">
		{#if file.failure !== null}
			<ReadFailed what="The file" failure={file.failure} onretry={() => file.again()} />
		{:else if file.size === 0}
			{@render said('This file is empty.')}
		{:else if file.kind === null}
			<Spinner label="Reading the file…" showLabel />
		{:else if file.reading}
			<div class="flex w-80 flex-col items-center gap-3">
				<Progress
					value={file.arrived}
					max={file.size ?? file.arrived}
					aria-label="How much of the file is here"
				/>
				<p class="text-sm tabular-nums" data-testid="file-arrived">
					{formatBytes(file.arrived)} of {size}
				</p>
				<Button variant="secondary" size="sm" onclick={() => file.stop()}>Stop</Button>
			</div>
		{:else if broken}
			{@render said('This browser cannot show the file. Save it to open it with another program.')}
		{:else if shows === null}
			{@render said(
				'A file of this kind is not shown here. Save it to open it with another program.',
			)}
		{:else if file.blob === null}
			<div class="flex flex-col items-center gap-3">
				<p class="text-sm">This {NOUN[shows]} is {size}.</p>
				<Button variant="secondary" size="sm" onclick={() => void file.readOn()}
					>{shows === 'picture' ? 'Show it' : 'Play it'}</Button
				>
			</div>
		{:else if shows === 'sound'}
			<audio
				controls
				autoplay
				class="w-full max-w-xl"
				aria-label="The recording of {about}"
				{@attach showing(file.blob)}
				onloadedmetadata={played}
				onerror={() => (broken = true)}
			></audio>
		{:else}
			<!-- svelte-ignore a11y_media_has_caption -->
			<video
				controls
				autoplay
				playsinline
				class="max-h-full max-w-full rounded-md"
				aria-label="The film of {about}"
				{@attach showing(file.blob)}
				onloadedmetadata={played}
				onerror={() => (broken = true)}
			></video>
		{/if}
	</div>
{/if}
