<script lang="ts">
	// The line under a table's name: when it was last written, by whom, with which job and from which tables.
	import { page } from '$app/state';
	import { capitalised } from '#lib/capitalised.ts';
	import { catalogPath, shortNames } from '#lib/catalog-trail.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import { scopeOf, tableHref } from '#lib/scope.ts';
	import { listed, type Piece } from '#lib/sentence.ts';
	import Sentence from '#lib/Sentence.svelte';
	import { partErrored, type PartError } from './catalog.ts';
	import { versionName, versionSearch, type VersionProvenance } from './provenance.ts';

	let {
		written,
	}: {
		/** The table's last write; `null` where the catalog recorded none. */
		written: VersionProvenance | PartError | null;
	} = $props();

	/** The rest are behind the link to the version. */
	const MOST_NAMED = 3;

	const scope = $derived(scopeOf(page.params));

	function sentence(run: VersionProvenance): Piece[] {
		const versionHref = (name: string, version: number, branch?: string | null): string =>
			tableHref(scope, name, versionSearch(version, branch));
		const own = versionHref(run.table, run.version, run.branch);
		const who = run.author ? principalLabel(run.author) : null;

		const names = shortNames([run.table, ...run.inputs.map(({ name }) => name)]);
		const rest = run.inputs.length - MOST_NAMED;
		const sources: Piece[] = [
			...run.inputs.slice(0, MOST_NAMED).map(({ uuid, name, version, branch, standing }): Piece => {
				const at = versionName(version, branch);
				if (uuid === run.uuid)
					return { words: `its own ${at}`, href: versionHref(run.table, version, branch) };
				const words = `${names.get(name)} ${at}`;
				return standing
					? { words, title: catalogPath(name), href: versionHref(name, version, branch) }
					: `${words} (gone)`;
			}),
			...(rest > 0 ? [{ words: `${rest} more`, href: own }] : []),
			...(run.complete ? [] : ['tables that are not shown']),
		];
		const unnamed = [
			...(run.job ? [] : ['no job']),
			...(sources.length > 0 ? [] : ['no source table']),
		];
		return [
			'Last written ',
			{ at: run.committed_at, href: own },
			...(who ? [' by ', { words: who.text, title: who.title }] : []),
			...(run.job ? [' with the job ', { words: run.job }] : []),
			...(sources.length > 0 ? [', from ', ...listed(sources)] : []),
			'.',
			...(who ? [] : [' Who wrote it is not recorded.']),
			...(unnamed.length > 0
				? [` ${capitalised(unnamed.join(' and '))} ${unnamed.length > 1 ? 'are' : 'is'} named.`]
				: []),
		];
	}
</script>

<p class="text-muted-foreground max-w-[110ch] text-sm" data-testid="last-written">
	{#if partErrored(written)}
		When it was last written could not be read right now.
	{:else if written === null}
		No write of this table is recorded.
	{:else}
		<Sentence pieces={sentence(written)} />
	{/if}
</p>
