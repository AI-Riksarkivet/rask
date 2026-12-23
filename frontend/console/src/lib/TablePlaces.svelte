<script lang="ts">
	// Where a project's tables are: a bar for each namespace that holds some, and the namespaces that hold none.
	import { Button } from '@ui-kit/core/button';
	import { Spinner } from '@ui-kit/core/spinner';
	import { catalogPath, pathInWarehouse } from '#lib/catalog-trail.ts';
	import BarList from '#lib/chart/BarList.svelte';
	import type { TablePlaces } from '#lib/data/table-places.ts';
	import { failedInWords } from '#lib/failed-in-words.ts';
	import { KIND_ICONS } from '#lib/kind-icons.ts';
	import NothingHere from '#lib/NothingHere.svelte';
	import { figure, plural } from '#lib/plural.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { namespaceHref, warehouseHref } from '#lib/scope.ts';
	import { listed } from '#lib/sentence.ts';
	import Sentence from '#lib/Sentence.svelte';

	let {
		project,
		warehouses,
		answer,
		onretry,
	}: {
		project: string;
		warehouses: readonly string[];
		/** `undefined` while it is read. */
		answer: TablePlaces | undefined;
		onretry: () => void;
	} = $props();

	const FIRST = 12;
	const EMPTY_NAMED = 12;

	let all = $state(false);

	/** Below the warehouse, unless the project has several to tell apart. */
	const pathOf = $derived(warehouses.length > 1 ? catalogPath : pathInWarehouse);
	const places = $derived(answer?.places ?? []);
	const rows = $derived(
		(all ? places : places.slice(0, FIRST)).map(({ id, tables, beneath }) => ({
			key: id,
			name: pathOf(id),
			note: beneath ? 'and beneath' : undefined,
			value: tables,
			href: namespaceHref(project, id),
		})),
	);
	const empty = $derived(answer?.empty ?? []);
	const emptyWords = $derived.by(() => {
		const named = empty.slice(0, EMPTY_NAMED).map(pathOf);
		const rest = empty.length - named.length;
		return listed(rest > 0 ? [...named, `${figure(rest)} more`] : named);
	});
	/** Failures of single warehouses among others that were read. */
	const unread = $derived(answer?.unread ?? []);
	const wholeFailure = $derived(
		unread.length === warehouses.length ? (unread.find((u) => u.failure)?.failure ?? null) : null,
	);
</script>

{#if answer === undefined}
	<Spinner label="Counting the tables…" showLabel />
{:else if warehouses.length === 0}
	<NothingHere>This project has no warehouse yet, so it holds no table.</NothingHere>
{:else if wholeFailure !== null}
	<ReadFailed what="Where the tables are" failure={wholeFailure} {onretry} />
{:else}
	<div class="flex flex-col items-start gap-3">
		{#if places.length > 0}
			<div class="w-full">
				<BarList
					label="Tables by namespace"
					icon={KIND_ICONS.namespace}
					{rows}
					most={places[0]?.tables ?? 1}
					words={(n) => plural(n, 'table')}
				/>
			</div>
			{#if rows.length < places.length}
				<Button variant="secondary" size="sm" onclick={() => (all = true)}
					>Show all {figure(places.length)}</Button
				>
			{/if}
		{:else if answer.tables === 0 && empty.length === 0 && unread.length === 0}
			<NothingHere>No namespace yet, so no table either.</NothingHere>
		{/if}
		<div class="text-muted-foreground flex max-w-[78ch] flex-col gap-1 text-sm">
			{#if empty.length > 0}
				<p class="m-0" data-testid="places-empty">
					No table yet in <Sentence pieces={emptyWords} />.
				</p>
			{/if}
			{#if answer.unseen > 0}
				<p class="m-0">
					{plural(answer.unseen, 'more table lies', 'more tables lie')} in namespaces you may not see.
				</p>
			{/if}
			{#each unread as { warehouse, failure } (warehouse)}
				<p class="m-0" data-testid="places-unread">
					<Sentence
						pieces={[
							'The tables of ',
							{ words: warehouse, href: warehouseHref(project, warehouse) },
							failure === null
								? ' are not counted here: the project has too many warehouses.'
								: ` could not be counted: ${failedInWords(failure)}.`,
						]}
					/>
				</p>
			{/each}
		</div>
	</div>
{/if}
