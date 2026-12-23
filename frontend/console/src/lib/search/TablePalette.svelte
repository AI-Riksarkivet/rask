<script lang="ts">
	// Searches the tables the reader may see by name and opens the one picked; ⌘K or Ctrl+K opens it on every page. A
	// link names the open project, and the table's page moves on to the right one (`ScopeCheck`).
	import { Search } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import * as Command from '@ui-kit/core/command';
	import { Kbd } from '@ui-kit/core/kbd';
	import { leafSegment, parentNamespace } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { fetchTables } from '#lib/data/remote/catalog.api.ts';
	import { tableHref, type Scope } from '#lib/scope.ts';
	import { failedRead } from '#lib/sidebar/tree.ts';
	import Matched from './Matched.svelte';
	import { SettledText } from '#lib/settled-text.svelte.ts';

	let { scope }: { scope: Scope } = $props();

	let open = $state(false);
	const text = new SettledText();

	/** How many tables the palette lists. */
	const FOUND = 20;

	function openChange(next: boolean): void {
		open = next;
		if (!next) text.clear();
	}

	// The read and its answer are separate deriveds, because a derived does not track the state of a read that it
	// created itself.
	const read = $derived(
		text.settled === '' ? null : fetchTables({ q: text.settled, enough: FOUND }),
	);
	// While the reader types, the last text's rows are hidden, so that Enter cannot open one of them.
	const answer = $derived(text.current ? read?.current : undefined);
	const tables = $derived(answer?.ok ? answer.data.tables : []);

	const isMac = typeof navigator !== 'undefined' && /Mac|iPhone|iPad/.test(navigator.userAgent);

	function onkeydown(event: KeyboardEvent): void {
		if (event.key.toLowerCase() === 'k' && (event.metaKey || event.ctrlKey) && !event.altKey) {
			event.preventDefault();
			openChange(!open);
		}
	}
</script>

<svelte:window {onkeydown} />

<Button
	variant="ghost"
	size="sm"
	class="gap-2"
	aria-keyshortcuts={isMac ? 'Meta+K' : 'Control+K'}
	onclick={() => openChange(true)}
>
	<Search aria-hidden="true" />
	Jump to a table
	<Kbd aria-hidden="true">{isMac ? '⌘K' : 'Ctrl K'}</Kbd>
</Button>

<Command.Dialog
	bind:open={() => open, openChange}
	label="Jump to a table"
	description="Search the tables you can see by name, then open one."
	shouldFilter={false}
	noun={{ one: 'table', other: 'tables' }}
>
	<Command.Input
		bind:value={() => text.typed, (next) => text.type(next)}
		placeholder="Table name or uuid…"
		hint="Esc"
		data-testid="table-palette-input"
	/>
	{#if text.typed.trim() === ''}
		<Command.Empty>Type part of a table’s name.</Command.Empty>
	{:else if answer === undefined}
		<Command.Loading>Searching…</Command.Loading>
	{:else if answer !== undefined && !answer.ok}
		<p class="text-muted-foreground px-3 py-6 text-center text-sm" role="status">
			The tables could not be searched: {failedRead(answer)}.
		</p>
	{:else if answer?.ok && tables.length === 0}
		<Command.Empty>No table you can see matches.</Command.Empty>
	{/if}
	<Command.List>
		{#each tables as table (table.uuid)}
			<Command.LinkItem
				value={table.uuid}
				href={tableHref(scope, table.name)}
				onSelect={() => openChange(false)}
			>
				<span class="flex min-w-0 items-baseline gap-2" title={catalogPath(table.name)}>
					<span class="max-w-full shrink-0 truncate"
						><Matched text={leafSegment(table.name)} match={text.settled} /></span
					>
					<span class="text-muted-foreground truncate text-xs"
						><Matched text={catalogPath(parentNamespace(table.name))} match={text.settled} /></span
					>
				</span>
			</Command.LinkItem>
		{/each}
	</Command.List>
	{#if answer?.ok && answer.data.more}
		<p class="text-muted-foreground border-t px-3 py-2 text-xs" role="status">
			The first {tables.length} matches. Type more of the name.
		</p>
	{/if}
</Command.Dialog>
