<script lang="ts">
	// The versions of a table's main branch, newest first and a page at a time, with the chosen one beside them or, where it
	// is narrow, beneath, and the table's branches and tags. The address names the one chosen, as `?version=` and `?branch=`.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { SearchInput } from '@ui-kit/core/search-input';
	import { Select } from '@ui-kit/core/select';
	import { Spinner } from '@ui-kit/core/spinner';
	import { RefreshCw } from '@lucide/svelte';
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import { failedInWords } from '#lib/failed-in-words.ts';
	import NothingHere from '#lib/NothingHere.svelte';
	import { figure } from '#lib/plural.ts';
	import { keptInWords, type EffectivePolicy } from '#lib/policies.ts';
	import { principalWords } from '#lib/remote/principal-names.svelte.ts';
	import { tableHref } from '#lib/scope.ts';
	import type { HistoryRow, TableHistory, TableTag } from './catalog.ts';
	import {
		didWords,
		isFirst,
		KIND_WORDS,
		KINDS,
		kindOf,
		versionLabel,
		type CommitKind,
	} from './commit-words.ts';
	import { commitIn } from './provenance.ts';
	import { fetchTableLog, LOG_PAGE_SIZE } from './remote/catalog.api.ts';
	import SchemaDiff from './table-detail/SchemaDiff.svelte';
	import TableRefs from './TableRefs.svelte';
	import VersionList from './VersionList.svelte';
	import VersionPanel from './VersionPanel.svelte';

	let {
		table,
		tags,
		branches,
		currentVersion,
		effectivePolicy,
		onreload,
		frame = 'page',
		hrefOf = tableHref,
	}: {
		table: string;
		/** `null` where they could not be read, and so for `branches`. */
		tags: TableTag[] | null;
		branches: [string, { createAt?: number; manifestSize?: number | null }][] | null;
		/** The newest version the page has read. */
		currentVersion: number | null;
		/** `null` where it was not read. */
		effectivePolicy: EffectivePolicy | null;
		/** Reads the rest of the page again, which names the newest version and the last write. */
		onreload: () => Promise<void>;
		/** In a panel the tab above has the heading. */
		frame?: 'page' | 'panel';
		/** Where the other tables lead; their own pages unless given. */
		hrefOf?: typeof tableHref;
	} = $props();

	/** Fewer versions than this are read at a glance, with no filter. */
	const FILTERED_FROM = 6;

	// The reads and their answers are separate deriveds, because a derived does not track the state of a read that it
	// created itself.
	let olderTokens = $state<string[]>([]);
	const reads = $derived.by(() => {
		// A write from elsewhere on the page moves the table's version, and the newest page is then read again.
		void currentVersion;
		return [
			fetchTableLog({ table }),
			...olderTokens.map((pageToken) => fetchTableLog({ table, pageToken })),
		];
	});
	const newest = $derived(reads[0]);
	const loading = $derived(reads.some((read) => read.loading));
	/** The pages read, up to the first that failed or that no longer begins where the one before it ends: a write and a
	 *  clean-up move that. */
	const pages = $derived.by(() => {
		const answered: TableHistory[] = [];
		for (const [at, read] of reads.entries()) {
			const answer = read.current;
			if (!answer?.ok || (at > 0 && olderTokens[at - 1] !== answered.at(-1)?.page_token)) break;
			answered.push(answer.data);
		}
		return answered;
	});
	const versions = $derived(pages.length > 0 ? pages.flatMap((p) => p.versions) : null);
	const newestListed = $derived(versions?.[0]?.version ?? null);
	const latest = $derived(newestListed ?? currentVersion);
	// Someone else's write can reach the list first. The rest of the page, which says when the table was last written,
	// is then read again.
	$effect(() => {
		if (newestListed !== null && currentVersion !== null && newestListed > currentVersion)
			void onreload().catch(() => undefined);
	});
	/** Where the versions older than those read begin; `null` once every one is read. */
	const nextToken = $derived(pages.at(-1)?.page_token ?? null);
	/** The page of older versions that is out or failed. */
	const older = $derived(
		nextToken !== null && olderTokens[pages.length - 1] === nextToken
			? reads[pages.length]
			: undefined,
	);

	/** Why the versions, or a page of older ones, could not be read. */
	const problem = $derived.by((): string | null => {
		const failed = [newest, older].find(
			(read) => read !== undefined && (read.error !== undefined || read.current?.ok === false),
		);
		if (failed === undefined) return null;
		if (failed.error !== undefined)
			return `The catalog’s answer could not be read: ${String(failed.error)}`;
		const answer = failed.current;
		if (answer === undefined || answer.ok) return null;
		if (failed !== newest) return `The older versions could not be read: ${failedInWords(answer)}.`;
		switch (answer.status) {
			case 401:
				return 'Sign in to see the versions of this table.';
			case 403:
				return 'You may not see the versions of this table: that needs the right to see its metadata.';
			case 404:
				return 'The versions of this table were not found. The table may have gone since the page read it.';
			default:
				return `The versions could not be read: ${failedInWords(answer)}.`;
		}
	});

	/** Reads the newest page again, and the rest of the page, and drops the older ones. A failure is shown from the read. */
	async function reload(): Promise<void> {
		olderTokens = [];
		await Promise.all([newest?.refresh(), onreload()]).catch(() => undefined);
	}
	function loadOlder(): void {
		if (older !== undefined) void older.refresh().catch(() => undefined);
		else if (nextToken !== null)
			olderTokens = [...olderTokens.slice(0, pages.length - 1), nextToken];
	}

	/** Whether a clean-up took versions; false until every one that is left has been read. How many it took is not known,
	 *  because a table made as a clone began at a later one. */
	const someGone = $derived.by((): boolean => {
		const oldest = versions?.at(-1);
		if (versions === null || oldest === undefined || latest === null || nextToken !== null)
			return false;
		return !isFirst(oldest) || latest - oldest.version + 1 > versions.length;
	});

	const tagsOf = (version: number): string[] =>
		(tags ?? []).filter(([, tag]) => tag.version === version && !tag.branch).map(([name]) => name);

	/** A kind, or the versions that set the table's columns, whatever else they did. */
	type Filter = CommitKind | 'all' | 'columns';
	const passes = (row: HistoryRow, filter: Filter): boolean =>
		filter === 'all' || (filter === 'columns' ? row.schema_set === true : kindOf(row) === filter);
	const FILTER_WORDS: Readonly<Record<Filter, string>> = {
		...KIND_WORDS,
		all: 'All versions',
		columns: 'Sets the columns',
	};
	let filter = $state<string>('all');
	let search = $state('');

	const filters = $derived(
		(['all', 'columns', ...KINDS] as const)
			.map((name) => ({
				name,
				count: (versions ?? []).filter((row) => passes(row, name)).length,
			}))
			.filter(({ count }) => count > 0),
	);
	const chosenFilter = $derived(filters.find(({ name }) => name === filter)?.name ?? 'all');

	const words = (row: HistoryRow): string =>
		[
			`v${row.version}`,
			didWords(row),
			row.job,
			row.author ? principalWords(row.author) : '',
			row.predicate,
			...tagsOf(row.version),
		]
			.join(' ')
			.toLowerCase();
	const wanted = $derived(search.trim().toLowerCase());
	const shown = $derived(
		(versions ?? []).filter(
			(row) => passes(row, chosenFilter) && (wanted === '' || words(row).includes(wanted)),
		),
	);

	const asked = $derived(commitIn(page.url.searchParams));
	/** The one shown beside the list: the one the address names, else the newest listed. */
	const chosen = $derived.by((): { version: number; branch?: string } | null => {
		const newestShown = shown[0]?.version ?? latest;
		return asked ?? (newestShown === null ? null : { version: newestShown });
	});
	const chosenRow = $derived(
		chosen === null || chosen.branch !== undefined
			? null
			: (versions?.find((row) => row.version === chosen.version) ?? null),
	);
	const unlisted = $derived.by((): string => {
		if (chosen?.branch !== undefined)
			return `It is on the branch ${chosen.branch}. The list shows the versions of main.`;
		if (versions === null || chosen === null) return '';
		if (latest !== null && chosen.version > latest)
			return `The latest version that this page has read is v${latest}. Reload to see whether there is a newer one.`;
		return nextToken !== null && chosen.version < (versions.at(-1)?.version ?? 0)
			? `It is older than the newest ${versions.length}, which are the ones listed.`
			: 'It is not a version of the table now: a clean-up removed it, or it never was one.';
	});

	function choose(version: number | null): void {
		const url = new URL(page.url.href);
		url.searchParams.delete('branch');
		if (version === null) url.searchParams.delete('version');
		else url.searchParams.set('version', String(version));
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- the current page's own URL with another version
		void goto(url, { replace: true, reset: false });
	}

	let restoreNote = $state<string | null>(null);
	async function restored(): Promise<void> {
		choose(null);
		await reload();
	}

	const versionOptions = $derived(
		(versions ?? []).map((row) => ({ value: String(row.version), label: versionLabel(row) })),
	);
</script>

{#snippet panel()}
	{#if chosen !== null}
		{#key `${chosen.version}@${chosen.branch ?? ''}`}
			<VersionPanel
				{table}
				version={chosen.version}
				branch={chosen.branch}
				row={chosenRow}
				{unlisted}
				tags={chosen.branch === undefined ? tagsOf(chosen.version) : []}
				{latest}
				{versionOptions}
				{hrefOf}
				onask={() => {
					if (asked === null) choose(chosen.version);
				}}
				onrestored={restored}
				onnote={(note) => (restoreNote = note)}
			/>
		{/key}
	{/if}
{/snippet}

<div class="@container flex flex-col gap-7">
	<section class="flex flex-col gap-3" aria-labelledby="versions-heading">
		<div class="flex items-start gap-3">
			<div class="flex min-w-0 flex-col gap-1">
				<h2 id="versions-heading" class={['text-base', { 'sr-only': frame === 'panel' }]}>
					Versions
				</h2>
				<p class="text-muted-foreground text-sm">
					Every write makes a new version, and an older one can be restored.
				</p>
			</div>
			<Button variant="ghost" size="sm" class="ml-auto" onclick={reload} disabled={loading}>
				<RefreshCw aria-hidden="true" />
				{loading ? 'Reading…' : 'Reload'}
			</Button>
		</div>
		{#if problem !== null}
			<Alert.Root variant="warning" size="sm" data-testid="versions-problem">
				<Alert.Title>{problem}</Alert.Title>
			</Alert.Root>
		{/if}
		{#if restoreNote}
			<Alert.Root variant="info" size="sm"><Alert.Title>{restoreNote}</Alert.Title></Alert.Root>
		{/if}
		{#if versions === null}
			{#if problem === null}
				<Spinner label="Reading the versions…" showLabel />
			{:else if asked !== null}
				<div class="rounded-lg border">{@render panel()}</div>
			{/if}
		{:else if versions.length === 0}
			<NothingHere>This table has no version yet.</NothingHere>
		{:else}
			{#if versions.length >= FILTERED_FROM}
				<div class="flex gap-2">
					<Select
						bind:value={() => chosenFilter, (next) => (filter = next)}
						ariaLabel="Show"
						size="sm"
						options={filters.map(({ name, count }) => ({
							value: name,
							label: `${FILTER_WORDS[name]} (${figure(count)})`,
						}))}
					/>
					<SearchInput
						size="sm"
						class="w-64"
						bind:value={search}
						label="Search the versions"
						placeholder="A person, a job, a tag…"
					/>
				</div>
			{/if}
			<div
				class="grid grid-cols-1 overflow-hidden rounded-lg border @2xl:grid-cols-[20rem_minmax(0,1fr)]"
				data-testid="versions"
			>
				<div class="flex min-w-0 flex-col border-b @2xl:border-r @2xl:border-b-0">
					{#if shown.length === 0}
						<NothingHere class="p-4"
							>{nextToken === null
								? 'No version matches.'
								: `None of the newest ${figure(versions.length)} versions matches.`}</NothingHere
						>
					{:else}
						<VersionList
							rows={shown}
							{tagsOf}
							{latest}
							chosen={chosenRow?.version ?? null}
							onchoose={choose}
						/>
					{/if}
					{#if nextToken !== null}
						<div class="border-t p-2">
							<Button
								variant="ghost"
								size="sm"
								class="w-full"
								onclick={loadOlder}
								disabled={loading}
							>
								Load {LOG_PAGE_SIZE} older versions
							</Button>
						</div>
					{/if}
				</div>
				{@render panel()}
			</div>
			{#if someGone}
				<p class="text-muted-foreground text-sm" data-testid="versions-gone">
					The versions that are not listed were removed to free space.
					{#if effectivePolicy?.cleanup_enabled}{keptInWords(effectivePolicy)}{/if}
				</p>
			{/if}
		{/if}
	</section>
	<TableRefs {table} {tags} {branches} {versionOptions} />
	<SchemaDiff {table} {versionOptions} currentVersion={latest} />
</div>
