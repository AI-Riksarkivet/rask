<script lang="ts">
	// A table's first rows, on its page and in the workbench, at the version and with the columns the address names. Key it by
	// the table, or the limit typed carries over to the next one.
	import {
		createSvelteTable,
		DataTable,
		getCoreRowModel,
		getPaginationRowModel,
		renderSnippet,
		type ColumnDef,
		type PaginationState,
	} from '@ui-kit/core/data-table';
	import { Maximize2, ShieldAlert } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import * as Popover from '@ui-kit/core/popover';
	import { Select } from '@ui-kit/core/select';
	import * as Alert from '@ui-kit/core/alert';
	import * as Empty from '@ui-kit/core/empty';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { tableFromIPC } from 'apache-arrow';
	import { untrack } from 'svelte';
	import { fadeEdges } from '#lib/list/fade-edges.ts';
	import { commitTick, liveRead } from '#lib/live/tick.svelte.ts';
	import { refusalReason } from '#lib/access/levels.ts';
	import { rowsThatFit, unconfirmed } from '#lib/api/client.ts';
	import { leafSegment } from '#lib/api/identifiers.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { queryTableRows, type TableTag } from './catalog';
	import FileCell from './cells/FileCell.svelte';
	import FileWindow, { type OpenedFile } from './cells/FileWindow.svelte';
	import { previewColumns, type PreviewColumn } from './cells/preview-columns.ts';
	import { isNumber, valueText } from './cells/value-text.ts';
	import ValueWindow, { type OpenedValue } from './cells/ValueWindow.svelte';
	import { choiceIn, pickedValue, versionOptions, versionPicked } from './preview-choice.ts';
	import { fetchTableLog } from './remote/catalog.api';
	import { fetchSchemaAt } from './remote/table-health.api';
	import { shortType, type SchemaField } from './table-detail/type-name';
	import TypeName from './table-detail/TypeName.svelte';

	let {
		table,
		latest,
		tags,
		fields: latestFields,
		frame = 'page',
	}: {
		table: string;
		/** The newest version its page has read of; `null` where the catalog told none. */
		latest: number | null;
		/** `null` where they could not be read. */
		tags: TableTag[] | null;
		/** The columns of the latest version. */
		fields: SchemaField[];
		/** In a panel the tab above has the heading. */
		frame?: 'page' | 'panel';
	} = $props();

	const uid = $props.id();
	const DEFAULT_LIMIT = 50;
	const MAX_LIMIT = 500;
	/** A text of more characters is given a width, and takes a second line. */
	const ONE_LINE = 40;

	let limit = $state<number | null>(DEFAULT_LIMIT);
	let shown = $state.raw<PreviewColumn[]>([]);
	/** Each row by its place in the version, counted from 0; `null` while they are read, and after a failure. */
	let rows = $state.raw<number[] | null>(null);
	/** `null` until the first answer. */
	let lastStatus = $state<number | null>(null);
	/** The catalog's own reason for refusing the read. */
	let refusal = $state('');
	/** How many rows were read where fewer fit than were asked for. */
	let fitted = $state<number | null>(null);
	let parseError = $state<string | null>(null);
	let loading = $state(true);

	const choice = $derived(choiceIn(page.url.searchParams));
	const narrowed = $derived(choice.version !== undefined || choice.columns !== undefined);

	const logRead = $derived(fetchTableLog({ table }));
	const logAnswer = $derived(logRead.current);
	const log = $derived(logAnswer?.ok ? logAnswer.data : null);
	/** Why the versions are not known. */
	const logUnread = $derived.by((): string | null => {
		if (logRead.error !== undefined) return 'the catalog’s answer could not be read';
		return logAnswer?.ok === false ? refusalReason(logAnswer.status, logAnswer.detail) : null;
	});
	const versions = $derived(
		versionOptions(log?.versions.map((row) => row.version) ?? [], tags ?? [], choice),
	);
	/** The version whose rows are read. The newest is named too, since a file of a row is asked for by the row's place, and
	 *  the next commit can move it. */
	const version = $derived(choice.version ?? log?.versions[0]?.version ?? latest ?? undefined);

	// Columns come and go between versions. The schema door is asked for main's alone.
	const schemaRead = $derived(
		choice.version === undefined || choice.branch !== undefined
			? null
			: fetchSchemaAt({ table, version: choice.version }),
	);
	const schema = $derived(schemaRead?.current);
	/** The columns of the version shown; `null` while they are read, where that failed, and on a branch. */
	const known = $derived(
		choice.version === undefined ? latestFields : schema?.ok ? schema.data : null,
	);
	/** With any the address names that the version does not have, so that they can be unchecked. */
	const columnNames = $derived([
		...new Set([...(known ?? []).map((f) => f.name), ...(choice.columns ?? [])]),
	]);
	const columnsShown = $derived(
		choice.columns
			? known
				? `${choice.columns.length} of ${columnNames.length}`
				: `${choice.columns.length} chosen`
			: known
				? `all ${known.length}`
				: 'all',
	);
	const shownColumns = $derived(new Set(choice.columns ?? columnNames));

	function setAddress(change: (params: URLSearchParams) => void): void {
		const url = new URL(page.url.href);
		change(url.searchParams);
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- the current page's own URL with another choice
		void goto(url, { replace: true, reset: false });
	}
	function pickVersion(value: string): void {
		const { version, branch } = versionPicked(value);
		setAddress((params) => {
			if (version === undefined) params.delete('version');
			else params.set('version', String(version));
			if (branch === undefined) params.delete('branch');
			else params.set('branch', branch);
		});
	}
	/** Every column is the absence of a choice, so a column added later is shown too. */
	function showColumns(names: readonly string[]): void {
		setAddress((params) => {
			params.delete('column');
			if (names.length < columnNames.length)
				for (const name of names) params.append('column', name);
		});
	}
	const toggleColumn = (name: string): void =>
		showColumns(columnNames.filter((n) => (n === name) !== shownColumns.has(n)));

	const unauthorized = $derived(rows === null && !loading && lastStatus === 401);
	// With a choice made, a 403 can be about that choice alone, so the catalog's own reason is shown.
	const denied = $derived(rows === null && !loading && lastStatus === 403 && !narrowed);
	const failed = $derived(rows === null && parseError === null);
	/** No answer came. It stands while the rows are asked for again. */
	const offline = $derived(
		failed && lastStatus !== null && unconfirmed({ status: lastStatus })
			? { status: lastStatus }
			: null,
	);
	const refused = $derived(failed && !loading && !unauthorized && !denied && !offline);

	/** The newest load; an older one's answer is dropped. */
	let newest = 0;

	async function load(): Promise<void> {
		const requested = table;
		const asked = { ...choice, version };
		const mine = ++newest;
		const n = Math.min(Math.max(limit ?? DEFAULT_LIMIT, 1), MAX_LIMIT);
		loading = true;
		parseError = null;
		let res = await queryTableRows(requested, n, asked);
		const fit = res.ok ? null : rowsThatFit(res);
		if (fit !== null && mine === newest) res = await queryTableRows(requested, fit, asked);
		if (mine !== newest) return;
		fitted = res.ok ? fit : null;
		if (res.ok) {
			try {
				const answer = tableFromIPC(new Uint8Array(res.data));
				shown = previewColumns(answer, { table: requested, version: asked.version });
				rows = Array.from({ length: answer.numRows }, (_, row) => row);
				const lastPage = Math.max(0, Math.ceil(rows.length / pagination.pageSize) - 1);
				if (pagination.pageIndex > lastPage) pagination = { ...pagination, pageIndex: lastPage };
				lastStatus = 200;
			} catch (err) {
				rows = null;
				parseError = `preview response is not readable Arrow IPC: ${String(err)}`;
			}
		} else {
			rows = null;
			lastStatus = res.status;
			refusal = res.detail;
		}
		loading = false;
	}

	// A commit of anyone's shows in the log first, and the rows are then read at the version it made.
	let mounted = false;
	liveRead(commitTick, () => {
		if (mounted) void logRead.refresh();
		mounted = true;
	});
	const wanted = $derived(JSON.stringify({ ...choice, version }));
	$effect(() => {
		void wanted;
		untrack(() => void load());
	});

	let pagination = $state<PaginationState>({ pageIndex: 0, pageSize: 10 });
	let openedFile = $state.raw<OpenedFile | null>(null);
	let openedValue = $state.raw<OpenedValue | null>(null);

	/** Opens a file, and turns to its page of the rows, so that closing the window leaves the reader at its cell. */
	function openFile(next: OpenedFile | null): void {
		openedFile = next;
		if (next !== null)
			pagination = { ...pagination, pageIndex: Math.floor(next.row / pagination.pageSize) };
	}
	/** By the column's name, since the rows may have been read again under an open window. */
	const cellId = ({ column, row }: OpenedFile): string =>
		`${uid}-file-${shown.findIndex(({ field }) => field.name === column.field.name)}-${row}`;
	let section = $state<HTMLElement>();
	/** In the window that the rows are in, which a panel can have of its own. */
	const cellOf = (file: OpenedFile): HTMLElement | null =>
		section?.ownerDocument.getElementById(cellId(file)) ?? null;

	const AT_THE_RIGHT = { headerClass: 'text-right', cellClass: 'text-right tabular-nums' };
	const columns = $derived(
		shown.map((column): ColumnDef<number> => ({
			id: column.field.name,
			header: () => renderSnippet(headerCell, column.described),
			cell: ({ row }) =>
				renderSnippet(column.files === null ? valueCell : fileCell, { column, row: row.original }),
			meta: isNumber(column.field.type) ? AT_THE_RIGHT : {},
		})),
	);

	const held = $derived(rows ?? []);
	const grid = createSvelteTable({
		// Or each commit to the table would take the reader back to the first page.
		autoResetPageIndex: false,
		get data() {
			return held;
		},
		get columns() {
			return columns;
		},
		state: {
			get pagination() {
				return pagination;
			},
		},
		onPaginationChange: (u) => (pagination = typeof u === 'function' ? u(pagination) : u),
		getCoreRowModel: getCoreRowModel(),
		getPaginationRowModel: getPaginationRowModel(),
	});
</script>

{#snippet headerCell(field: SchemaField)}
	<span class="flex flex-col gap-0.5 py-1.5">
		<span class="text-foreground font-mono">{field.name}</span>
		<span class="text-xs font-normal"><TypeName {field} /></span>
	</span>
{/snippet}
{#snippet nothing(word: string)}
	<span class="text-muted-foreground">{word}</span>
{/snippet}
{#snippet fileCell({ column, row }: OpenedFile)}
	{@const file = column.files?.[row] ?? null}
	{#if file === null}
		{@render nothing('null')}
	{:else}
		<FileCell
			id={cellId({ column, row })}
			{file}
			about="{column.field.name}, row {row + 1}"
			onopen={() => openFile({ column, row })}
		/>
	{/if}
{/snippet}
{#snippet valueCell({ column, row }: OpenedFile)}
	{@const value = column.values.get(row) as unknown}
	{#if value === null || value === undefined}
		{@render nothing('null')}
	{:else}
		{@const text = valueText(column.field, value)}
		{#if text.short === ''}
			{@render nothing('empty')}
		{:else if text.cut}
			<button
				type="button"
				class={[
					'hover:bg-accent focus-visible:outline-ring -m-1 flex items-start gap-2 rounded-md p-1 text-left focus-visible:outline-2',
					text.short.length > ONE_LINE ? 'w-88' : 'max-w-88 min-w-56',
				]}
				onclick={({ currentTarget }) =>
					(openedValue = {
						from: currentTarget,
						about: `${column.field.name}, row ${row + 1}`,
						type: shortType(column.described),
						text: text.whole(),
						code: text.code,
					})}
			>
				<span
					class={[
						'line-clamp-2 whitespace-normal [overflow-wrap:anywhere]',
						{ 'font-mono text-xs': text.code },
					]}>{text.short}</span
				>
				<Maximize2 aria-hidden="true" class="text-muted-foreground mt-0.5 size-3.5 shrink-0" />
				<span class="sr-only">Show all of it</span>
			</button>
		{:else}
			<span
				class={[
					{
						'font-mono text-xs': text.code,
						'block w-80 whitespace-normal [overflow-wrap:anywhere]': text.short.length > ONE_LINE,
					},
				]}>{text.short}</span
			>
		{/if}
	{/if}
{/snippet}

<section bind:this={section} aria-labelledby="preview-heading">
	<h2 id="preview-heading" class={['mb-2 text-base', { 'sr-only': frame === 'panel' }]}>Preview</h2>
	{#if unauthorized}
		<Empty.Root size="sm" align="start" layout="horizontal">
			<Empty.Header>
				<Empty.Media variant="icon"><ShieldAlert /></Empty.Media>
				<Empty.Description class="group-data-[size=sm]/empty:text-sm">
					You are signed out. <a
						href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}
						>Sign in</a
					> to preview rows.
				</Empty.Description>
			</Empty.Header>
		</Empty.Root>
	{:else if denied}
		<Empty.Root size="sm" align="start" layout="horizontal">
			<Empty.Header>
				<Empty.Media variant="icon"><ShieldAlert /></Empty.Media>
				<Empty.Description class="group-data-[size=sm]/empty:text-sm"
					>You don't have read access to this table's data (can_read_data).</Empty.Description
				>
			</Empty.Header>
		</Empty.Root>
	{:else if offline}
		<ReadFailed what="The rows" failure={offline} onretry={() => void load()} />
	{:else if parseError}
		<Alert.Root variant="destructive">
			<Alert.Title>{parseError}</Alert.Title>
			<Alert.Description>
				<Button variant="secondary" size="sm" disabled={loading} onclick={load}>Try again</Button>
			</Alert.Description>
		</Alert.Root>
	{:else}
		<div class="mb-2.5 flex flex-wrap items-end gap-2">
			<Select
				bind:value={() => pickedValue(choice), pickVersion}
				ariaLabel="Version"
				options={versions}
			/>
			<Popover.Root>
				<Popover.Trigger>
					{#snippet child({ props }: { props: Record<string, unknown> })}
						<Button variant="secondary" disabled={columnNames.length === 0} {...props}>
							Columns: {columnsShown}
						</Button>
					{/snippet}
				</Popover.Trigger>
				<Popover.Content
					role="dialog"
					aria-label="Columns"
					align="start"
					class="flex w-64 flex-col gap-2 p-3"
				>
					<ul class="m-0 flex max-h-72 list-none flex-col gap-1 overflow-y-auto p-0">
						{#each columnNames as name, i (name)}
							<li class="flex items-center gap-2 text-sm">
								<!-- The catalog reads an empty choice as every column, so the last one stays. -->
								<Checkbox
									id="{uid}-column-{i}"
									checked={shownColumns.has(name)}
									disabled={shownColumns.size === 1 && shownColumns.has(name)}
									onCheckedChange={() => toggleColumn(name)}
								/>
								<label
									for="{uid}-column-{i}"
									class="min-w-0 flex-1 cursor-pointer font-mono [overflow-wrap:anywhere]"
									>{name}</label
								>
							</li>
						{/each}
					</ul>
					<Button
						variant="ghost"
						size="sm"
						disabled={choice.columns === undefined}
						onclick={() => showColumns(columnNames)}>All columns</Button
					>
				</Popover.Content>
			</Popover.Root>
			<Field.Root label="Rows" inline>
				{#snippet children(control)}
					<Input
						{...control}
						class="w-20"
						type="number"
						min="1"
						max={MAX_LIMIT}
						bind:value={limit}
					/>
				{/snippet}
			</Field.Root>
			<Button variant="secondary" disabled={loading} onclick={load}>{loading ? '…' : 'Load'}</Button
			>
		</div>
		{#if !tags}
			<p class="text-muted-foreground mb-2 text-sm">
				The tags could not be read right now, so no version is offered by its tag.
			</p>
		{/if}
		{#if logUnread !== null}
			<p class="text-muted-foreground mb-2 text-sm">
				The versions could not be listed, so only tagged ones are offered: {logUnread}.
			</p>
		{/if}
		{#if schema?.ok === false}
			<p class="text-muted-foreground mb-2 text-sm">
				The columns of v{choice.version} could not be read, so they cannot be chosen: {refusalReason(
					schema.status,
					schema.detail,
				)}.
			</p>
		{/if}
		{#if log?.page_token}
			<p class="text-muted-foreground mb-2 text-sm">
				Offered: the newest {log.versions.length} versions and every tagged one. Pick an older one in
				the list of its versions, and its rows are shown here.
			</p>
		{/if}
		{#if refused}
			<Alert.Root variant="warning" size="sm">
				<Alert.Title>{refusal}</Alert.Title>
			</Alert.Root>
		{:else}
			{#if fitted !== null && !loading}
				<p class="text-muted-foreground mb-2 text-sm" data-testid="preview-fitted">
					This table’s rows are large: only {fitted}
					{fitted === 1 ? 'row fits' : 'rows fit'} in one answer.
				</p>
			{/if}
			<div {@attach fadeEdges}>
				<DataTable
					table={grid}
					loading={loading && rows === null}
					refreshing={loading}
					emptyMessage={choice.version === undefined
						? 'No rows — the table is empty at its current version.'
						: `No rows — the table is empty at v${choice.version}.`}
				/>
			</div>
		{/if}
	{/if}
</section>

<FileWindow bind:opened={() => openedFile, openFile} table={leafSegment(table)} {cellOf} />
<ValueWindow bind:opened={openedValue} />
