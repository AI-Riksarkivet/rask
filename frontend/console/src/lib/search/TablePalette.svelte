<script lang="ts">
	// Jump to a table: a command palette (`@riksarkivet/ui/command`) opened from the top bar's button or
	// with ⌘K / Ctrl+K anywhere, which searches the catalog's table search door
	// (`GET /management/v1/tables?q=`, the tables the reader may see whose name holds the text) once typing
	// settles, and goes to the table picked. Each row is a link to the table's page under the open
	// project; the page moves to the project that holds it when that is another (`ScopeCheck`).
	import { Search } from '@lucide/svelte';
	import { onDestroy } from 'svelte';
	import { Button } from '@riksarkivet/ui/button';
	import * as Command from '@riksarkivet/ui/command';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { searchTables } from '#lib/data/remote/catalog.api.ts';
	import { tableHref, type Scope } from '#lib/scope.ts';
	import { failedRead } from '#lib/sidebar/tree.ts';

	let { scope }: { scope: Scope } = $props();

	let open = $state(false);
	let typed = $state('');
	let term = $state('');
	let timer: ReturnType<typeof setTimeout> | undefined;

	function search(next: string): void {
		typed = next;
		clearTimeout(timer);
		const text = next.trim();
		timer = setTimeout(() => (term = text), 200);
	}

	function openChange(next: boolean): void {
		open = next;
		if (!next) {
			clearTimeout(timer);
			typed = '';
			term = '';
		}
	}

	// The read and its answer are two deriveds: state a derived creates is not tracked by that same
	// derived, so one that created the read and read its answer would never see the answer land.
	const read = $derived(term === '' ? null : searchTables(term.slice(0, 255)));
	// The answer is for the word typed only once typing has settled on it: until then the last word's rows
	// are gone, so Enter never goes to a table the new word would not find.
	const settled = $derived(term === typed.trim());
	const answer = $derived(settled ? read?.current : undefined);
	const tables = $derived(answer?.ok ? answer.data : []);

	onDestroy(() => clearTimeout(timer));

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
	class="text-muted-foreground gap-2"
	aria-keyshortcuts={isMac ? 'Meta+K' : 'Control+K'}
	onclick={() => openChange(true)}
>
	<Search aria-hidden="true" />
	<span class="max-sm:sr-only">Jump to a table</span>
	<kbd
		class="bg-muted text-muted-foreground hidden px-1.5 font-sans text-xs sm:inline"
		aria-hidden="true">{isMac ? '⌘K' : 'Ctrl K'}</kbd
	>
</Button>

<Command.Dialog
	bind:open={() => open, openChange}
	label="Jump to a table"
	description="Search the tables you can see by name, then open one."
	shouldFilter={false}
	noun={{ one: 'table', other: 'tables' }}
>
	<Command.Input
		bind:value={() => typed, search}
		placeholder="Table name or uuid…"
		hint="Esc"
		data-testid="table-palette-input"
	/>
	{#if typed.trim() === ''}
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
				<span class="truncate font-mono">{catalogPath(table.name)}</span>
			</Command.LinkItem>
		{/each}
	</Command.List>
</Command.Dialog>
