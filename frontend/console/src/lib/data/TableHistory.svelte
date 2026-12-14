<script lang="ts">
	// #113 the commit log — one scannable table answering what changed and when, for every version
	// of a catalog table. It replaces the old three-column "Versions, branches & tags" block, which showed
	// `version | committed | manifest` for the newest ten and hid the rest.
	//
	// Where each column comes from, and why it can only come from there:
	//  · WHAT — Lance's own transaction log (`GET /management/v1/table/{id}/history`). Its `operation` is the FORMAT's
	//    vocabulary (`Overwrite`/`Append`/`Delete`/`Update`/`Merge`/`Rewrite`/`CreateIndex`/`Restore`), and
	//    its detail fields are whatever that operation carries — absent, not null, when it does not. So
	//    "what changed" is rendered from the keys present (see `summarizeChange`), never from a switch on
	//    the operation name.
	//  · WHEN — the row's own `timestamp`, an aware UTC time (rendered `…Z`); one carrying no offset is shown
	//    verbatim, never handed to `new Date()` (`committedAt`).
	//  · WHO and WHICH RUN — the commit the catalog recorded behind the version (`author`, `job`,
	//    `job_namespace`, `run_id` on the same row, ADR 0231): the log asks nothing per row.
	//
	// The rows themselves come from the FORMAT: the versions the log reports are the only versions that
	// exist. It is read a page at a time, newest first, and an older page on the reader's ask, following the
	// door's `page_token`.
	//
	// This file holds the read, the filters and the selection; the table view is `CommitLogTable`, the
	// selected commit's fields and actions `CommitPanel`, and the branches and tags `TableRefs`.
	import * as Alert from '@riksarkivet/ui/alert';
	import { Button } from '@riksarkivet/ui/button';
	import { Checkbox } from '@riksarkivet/ui/checkbox';
	import { Input } from '@riksarkivet/ui/input';
	import { StateStrip } from '@riksarkivet/ui/state-strip';
	import { RefreshCw, X } from '@lucide/svelte';
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import CommitLogTable from './CommitLogTable.svelte';
	import CommitPanel from './CommitPanel.svelte';
	import { committedAt, isSchemaChange, summarizeChange, type LogRow } from './history';
	import { fetchTableLog, LOG_PAGE_SIZE } from './remote/catalog.api';
	import SchemaDiff from './table-detail/SchemaDiff.svelte';
	import TableRefs from './TableRefs.svelte';
	import VersionRun from './VersionRun.svelte';

	let {
		table,
		tags,
		branches,
		currentVersion,
		onchange,
	}: {
		table: string;
		tags: [string, { version?: number; branch?: string | null }][];
		branches: [string, { createAt?: number; manifestSize?: number | null }][];
		/** The version the page believes is current, for the restore staleness check. */
		currentVersion: number | null;
		/** Reload the page's aggregate after a write (a restore/tag/branch changes it). */
		onchange: () => void;
	} = $props();

	// The log, a page at a time through the read layer: the first page, then each older page the reader
	// asked for, held per (table, page token). The reads and their answers are separate deriveds, since a
	// derived does not track the state of a read it created itself. A payload that drifts from the
	// contract rejects; say so — rendering from a half-understood payload is how a log starts lying.
	let olderTokens = $state<string[]>([]);
	const pageReads = $derived([
		fetchTableLog({ table }),
		...olderTokens.map((pageToken) => fetchTableLog({ table, pageToken })),
	]);
	const first = $derived(pageReads[0]);
	const loading = $derived(pageReads.some((read) => read.loading));
	const answer = $derived(first?.error === undefined ? first?.current : undefined);
	const failure = $derived(pageReads.find((read) => read.error !== undefined)?.error);
	/** Every page read so far, in order, while each answered; the rows stop at the first that did not. */
	const pages = $derived.by(() => {
		const answered = [];
		for (const read of pageReads) {
			const page = read.error === undefined ? read.current : undefined;
			if (!page?.ok) break;
			answered.push(page.data);
		}
		return answered;
	});
	const history = $derived(pages.length > 0 ? pages.flatMap((p) => p.versions) : null);
	/** Where the log continues below the oldest page read; `null` once the oldest version is read. */
	const nextToken = $derived(
		pages.length === pageReads.length ? (pages.at(-1)?.page_token ?? null) : null,
	);
	const olderFailure = $derived.by(() => {
		const failed = pageReads.slice(1).find((read) => read.current && !read.current.ok)?.current;
		return failed && !failed.ok ? failed : null;
	});
	const historyStatus = $derived(answer === undefined ? 0 : answer.ok ? 200 : answer.status);
	const historyDetail = $derived(answer !== undefined && !answer.ok ? answer.detail : '');
	const historyDrift = $derived(
		failure === undefined ? null : `history response drifted from the contract: ${String(failure)}`,
	);
	/** Read the log again from its newest page; a failure is held on the read and rendered from there. */
	function reloadLog(): Promise<void> {
		olderTokens = [];
		return (first?.refresh() ?? Promise.resolve()).catch(() => undefined);
	}
	function loadOlder(): void {
		if (nextToken !== null && !olderTokens.includes(nextToken))
			olderTokens = [...olderTokens, nextToken];
	}

	const tagsByVersion = $derived(
		tags.reduce<Record<number, string[]>>((acc, [name, tag]) => {
			if (tag.version != null) (acc[tag.version] ??= []).push(name);
			return acc;
		}, {}),
	);

	// The log's rows are the versions the FORMAT reports, newest first, as the log's pages answered them.
	const rows = $derived(
		(history ?? []).map((txn): LogRow => ({
			version: txn.version,
			txn,
			committed: committedAt(txn.timestamp),
			naive: txn.timestamp ?? null,
			author: txn.author ?? null,
			job: txn.job ?? null,
			jobNamespace: txn.job_namespace ?? null,
			runId: txn.run_id ?? null,
			refs: tagsByVersion[txn.version] ?? [],
			operation: txn.operation ?? null,
			change: summarizeChange(txn),
			schemaChange: isSchemaChange(txn),
		})),
	);

	// ── filters (the payoff of having an operation column at all) ──
	let opFilter = $state('');
	let schemaOnly = $state(false);
	let search = $state('');

	const opCounts = $derived.by(() => {
		const counts = rows.reduce<Record<string, number>>((acc, row) => {
			const key = row.operation ?? 'unreadable';
			acc[key] = (acc[key] ?? 0) + 1;
			return acc;
		}, {});
		return Object.entries(counts).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
	});

	// The operation filter is one state strip: one filter at a time, none pressed is every commit.
	const opItems = $derived(opCounts.map(([op, n]) => ({ value: op, label: op, count: n })));
	const haystack = (row: LogRow): string =>
		[
			`v${row.version}`,
			row.operation ?? '',
			row.change.map((b) => b.text).join(' '),
			row.refs.join(' '),
			row.author ?? '',
			row.job ?? '',
		]
			.join(' ')
			.toLowerCase();

	const filtered = $derived(
		rows.filter((row) => {
			if (opFilter && (row.operation ?? 'unreadable') !== opFilter) return false;
			if (schemaOnly && !row.schemaChange) return false;
			const q = search.trim().toLowerCase();
			return q === '' || haystack(row).includes(q);
		}),
	);

	// ── selection: the row's run, actions and raw fields hang off the selected commit (`CommitPanel`), so
	// a dense log stays scannable and the detail has room. The selection is the page's address
	// (`?version=`, and `?branch=` for a commit on a branch), so a lineage edge, an input of another run
	// and a shared link each open one commit. ──
	const selectedVersion = $derived.by((): number | null => {
		const wanted = page.url.searchParams.get('version');
		if (wanted === null || !/^\d+$/.test(wanted)) return null;
		return Number(wanted);
	});
	const selectedBranch = $derived(page.url.searchParams.get('branch') ?? undefined);
	const selected = $derived(
		selectedBranch === undefined
			? (filtered.find((r) => r.version === selectedVersion) ?? null)
			: null,
	);
	/** A selected commit the log does not list: one on a branch (the log is main's), or one older than
	 *  the newest commits read. Its run is still the catalog's to answer. */
	const unlisted = $derived(
		selectedVersion !== null &&
			(selectedBranch !== undefined ||
				(history !== null && !rows.some((r) => r.version === selectedVersion))),
	);
	function showVersion(version: number | null): void {
		const url = new URL(page.url.href);
		url.searchParams.delete('branch');
		if (version === null) url.searchParams.delete('version');
		else url.searchParams.set('version', String(version));
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- the current page's own URL with a new selection
		void goto(url, { replace: true, reset: false });
	}
	function select(version: number): void {
		showVersion(selectedVersion === version && selectedBranch === undefined ? null : version);
	}
	let restoreNote = $state<string | null>(null);

	async function restored(): Promise<void> {
		showVersion(null);
		await reloadLog();
		onchange();
	}

	const summary = $derived(
		`${filtered.length} of ${rows.length} commit${rows.length === 1 ? '' : 's'} shown${
			nextToken !== null ? ` · the newest ${rows.length} read — older commits load below` : ''
		}`,
	);

	const versionOptions = $derived(
		rows.map((r) => ({ value: String(r.version), label: `v${r.version}` })),
	);
</script>

<section class="flex flex-col gap-3" aria-labelledby="commit-log-heading">
	<h2
		id="commit-log-heading"
		class="text-muted-foreground text-[0.6875rem] tracking-[0.07em] uppercase"
	>
		Commit log
	</h2>
	<p class="text-muted-foreground text-[0.8125rem]">
		Every version of this table, newest first, as Lance’s transaction log records it.
	</p>
	<p class="flex flex-wrap gap-x-4 gap-y-1 text-[0.8125rem]" data-testid="versions-summary">
		{#if currentVersion !== null}<span>Latest <span class="font-mono">v{currentVersion}</span></span
			>{/if}
		<span>{tags.length} tag{tags.length === 1 ? '' : 's'}</span>
		<span>{branches.length} branch{branches.length === 1 ? '' : 'es'}</span>
	</p>
	{#if historyDrift}
		<Alert.Root variant="destructive" size="sm"
			><Alert.Title>{historyDrift}</Alert.Title></Alert.Root
		>
	{:else if historyStatus === 404}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>
				The commit log of <code class="font-mono">{table}</code> was not found: the table may have gone
				since the page read it. No version is listed rather than one guessed.
			</Alert.Title>
		</Alert.Root>
	{:else if historyStatus === 403}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title
				>You may not read this table’s commit log: that needs read access to its metadata.</Alert.Title
			>
		</Alert.Root>
	{:else if historyStatus === 401}
		<Alert.Root variant="warning" size="sm"
			><Alert.Title>Sign in to read the commit log.</Alert.Title></Alert.Root
		>
	{:else if historyStatus === 0 && !loading && answer !== undefined}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>The catalog did not answer the commit-log request.</Alert.Title>
		</Alert.Root>
	{:else if historyStatus !== 200 && historyStatus !== 0}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>
				Commit log unavailable (HTTP {historyStatus}{historyDetail ? ` — ${historyDetail}` : ''}).
			</Alert.Title>
		</Alert.Root>
	{/if}
	<!-- Without the commit log there are no rows, so no operation to filter by and no schema toggle. -->
	{#if history !== null && opItems.length > 0}
		<StateStrip
			items={opItems}
			label="Filter by operation"
			multiple={false}
			bar={false}
			pressed={opFilter === '' ? [] : [opFilter]}
			onPressedChange={(next) => (opFilter = next[0] ?? '')}
		/>
	{/if}
	<div class="flex flex-wrap items-center gap-2">
		{#if history !== null}
			<label class="text-muted-foreground flex items-center gap-1.5 text-[0.8125rem]">
				<Checkbox bind:checked={schemaOnly} />
				Schema changes only
			</label>
		{/if}
		<Input
			class="h-8 min-w-30 flex-[1_1_160px] font-mono text-[0.8125rem]"
			bind:value={search}
			placeholder="a predicate, a tag, an author…"
			aria-label="Search the log"
		/>
		<Button variant="ghost" size="sm" onclick={reloadLog} disabled={loading}>
			<RefreshCw aria-hidden="true" />
			{loading ? 'Reading…' : 'Reload'}
		</Button>
	</div>
	<CommitLogTable
		rows={filtered}
		empty={rows.length === 0}
		loading={loading && history === null}
		{currentVersion}
		{selectedVersion}
		onselect={select}
		{summary}
	/>
	{#if olderFailure}
		<Alert.Root variant="warning" size="sm" data-testid="older-failed">
			<Alert.Title>
				The older commits could not be read (HTTP {olderFailure.status}{olderFailure.detail
					? ` — ${olderFailure.detail}`
					: ''}).
			</Alert.Title>
		</Alert.Root>
	{/if}
	{#if nextToken !== null}
		<Button variant="outline" size="sm" class="self-start" onclick={loadOlder} disabled={loading}>
			Load {LOG_PAGE_SIZE} older commits
		</Button>
	{/if}
	{#if restoreNote}
		<!-- The advisory outlives the panel: a successful restore closes the selection, and "this write was
		     NOT checked against the current tip" is exactly the sentence that must not vanish with it. -->
		<Alert.Root variant="info" size="sm"><Alert.Title>{restoreNote}</Alert.Title></Alert.Root>
	{/if}
	{#if selected}
		{#key selected.version}
			<CommitPanel
				{table}
				row={selected}
				{currentVersion}
				{versionOptions}
				onclose={() => showVersion(null)}
				onrestored={restored}
				onnote={(note) => (restoreNote = note)}
				{onchange}
			/>
		{/key}
	{:else if unlisted && selectedVersion !== null}
		{#key `${selectedVersion}@${selectedBranch ?? ''}`}
			<div class="bg-card mt-3 flex flex-col gap-3 p-4" data-testid="commit-panel">
				<div class="flex items-center gap-2">
					<span class="font-mono text-sm"
						>v{selectedVersion}{selectedBranch ? ` @ ${selectedBranch}` : ''}</span
					>
					<Button
						variant="ghost"
						size="icon-xs"
						class="ml-auto"
						aria-label="Close version {selectedVersion}"
						onclick={() => showVersion(null)}><X aria-hidden="true" /></Button
					>
				</div>
				<p class="text-muted-foreground text-[0.8125rem]">
					{selectedBranch
						? `This commit is on branch ${selectedBranch}; the log lists main's commits.`
						: `This commit is older than the newest ${rows.length} read; load older commits to list it.`}
				</p>
				<VersionRun {table} version={selectedVersion} branch={selectedBranch} />
			</div>
		{/key}
	{/if}
	<TableRefs {table} {tags} {branches} {versionOptions} {onchange} />
	<SchemaDiff {table} {versionOptions} {currentVersion} />
</section>
