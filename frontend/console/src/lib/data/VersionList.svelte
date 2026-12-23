<script lang="ts">
	// Versions of a table, newest first, one of them chosen. The arrow keys move between them, and Enter or a click chooses.
	import { Badge } from '@ui-kit/core/badge';
	import { ListRow } from '@ui-kit/core/list-row';
	import Moment from '#lib/Moment.svelte';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import type { HistoryRow } from './catalog.ts';
	import { didWords, rowsChanged } from './commit-words.ts';

	let {
		rows,
		tagsOf,
		latest,
		chosen,
		onchoose,
	}: {
		rows: readonly HistoryRow[];
		tagsOf: (version: number) => readonly string[];
		/** The table's newest version. */
		latest: number | null;
		chosen: number | null;
		onchoose: (version: number) => void;
	} = $props();

	/** The one row that the Tab key stops at. */
	const stop = $derived(
		rows.some((row) => row.version === chosen) ? chosen : (rows[0]?.version ?? null),
	);

	function move(event: KeyboardEvent & { currentTarget: HTMLElement }): void {
		const options = [...event.currentTarget.querySelectorAll<HTMLElement>('[role="option"]')];
		const at = options.findIndex((option) => option === document.activeElement);
		const to = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: options.length - 1 }[event.key];
		if (to === undefined) return;
		event.preventDefault();
		options[Math.max(0, Math.min(options.length - 1, to))]?.focus();
	}

	/** Brings the chosen row on view: an address can name a version far from the ones that are. */
	function showChosen(list: HTMLElement): void {
		void chosen;
		const row = list.querySelector<HTMLElement>('[aria-selected="true"]');
		if (row === null) return;
		const onView =
			row.offsetTop + row.offsetHeight > list.scrollTop &&
			row.offsetTop < list.scrollTop + list.clientHeight;
		if (!onView) list.scrollTop = row.offsetTop - list.clientHeight / 2;
	}
</script>

<div
	role="listbox"
	aria-label="Versions, newest first"
	tabindex="-1"
	class="divide-border/60 relative max-h-64 divide-y @2xl:max-h-128 overflow-y-auto"
	onkeydown={move}
	data-testid="version-list"
	{@attach showChosen}
>
	{#each rows as row (row.version)}
		{@const tags = tagsOf(row.version)}
		{@const changed = rowsChanged(row)}
		<ListRow
			class="items-start"
			label={didWords(row)}
			selection="option"
			selected={row.version === chosen}
			tabindex={row.version === stop ? 0 : -1}
			onclick={() => onchoose(row.version)}
		>
			{#snippet leading()}
				<span class="text-muted-foreground min-w-6 text-sm tabular-nums">v{row.version}</span>
			{/snippet}
			{#snippet description()}
				<span>{row.job ?? (row.author ? principalLabel(row.author).text : 'Nobody named')}</span>
				{#if tags.length > 0}
					<span class="pt-1">
						{#each tags as tag (tag)}<Badge variant="secondary" class="mr-1">{tag}</Badge>{/each}
					</span>
				{/if}
			{/snippet}
			{#snippet trailing()}
				<span class="flex flex-col items-end">
					<span class="flex h-5 items-center gap-1.5">
						{#if row.version === latest}<Badge variant="success">Latest</Badge>{/if}
						{#if changed}
							<span class="text-foreground text-sm tabular-nums" aria-hidden="true">{changed}</span>
							<span class="sr-only">{changed} rows</span>
						{/if}
					</span>
					<Moment at={row.timestamp} />
				</span>
			{/snippet}
		</ListRow>
	{/each}
</div>
