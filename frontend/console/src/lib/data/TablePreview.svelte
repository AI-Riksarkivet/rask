<script lang="ts">
	// A table's first rows, on its page and in the workbench, at the version and with the columns the address names. Key it by the table,
	// or the limit typed carries over to the next one.
	import {
		createSvelteTable,
		DataTable,
		getCoreRowModel,
		getPaginationRowModel,
		renderSnippet,
		type ColumnDef,
		type PaginationState,
	} from '@ui-kit/core/data-table';
	import { ShieldAlert } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import * as Popover from '@ui-kit/core/popover';
	import { Select } from '@ui-kit/core/select';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import * as Empty from '@ui-kit/core/empty';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { formatBytes } from '@ui-kit/core/utils';
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { tableFromIPC } from 'apache-arrow';
	import { commitTick, liveRead } from '#lib/live/tick.svelte.ts';
	import { refusalReason } from '#lib/access/levels.ts';
	import { rowsThatFit, unconfirmed } from '#lib/api/client.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { queryTableRows, type TableTag } from './catalog';
	import { choiceIn, pickedValue, versionOptions, versionPicked } from './preview-choice.ts';
	import { fetchTableLog } from './remote/catalog.api';
	import { fetchSchemaAt } from './remote/table-health.api';
	import type { SchemaField } from './table-detail/type-name';

	let {
		table,
		tags,
		fields: latestFields,
		frame = 'page',
	}: {
		table: string;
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

	type Column = { name: string; type: string };
	type Row = Record<string, unknown>;

	let limit = $state<number | null>(DEFAULT_LIMIT);
	let fields = $state<Column[]>([]);
	let rows = $state<Row[] | null>(null); // null while loading, and after a failure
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
		const asked = choice;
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
				const arrow = tableFromIPC(new Uint8Array(res.data));
				fields = arrow.schema.fields.map((f): Column => ({ name: f.name, type: String(f.type) }));
				const children = arrow.schema.fields.map((f) => arrow.getChild(f.name));
				rows = Array.from({ length: arrow.numRows }, (_, i): Row =>
					Object.fromEntries(arrow.schema.fields.map((f, j) => [f.name, children[j]?.get(i)])),
				);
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

	liveRead(
		commitTick,
		() => load(),
		() => JSON.stringify(choice),
	);

	/** A cell's value as text; a list or vector shows its first elements and its length. */
	function display(value: unknown): string {
		if (value == null) return '—';
		if (typeof value === 'bigint') return value.toString();
		if (typeof value === 'string') return value;
		if (typeof value === 'number' || typeof value === 'boolean') return String(value);
		if (value instanceof Date) return value.toISOString();
		const arrayLike = toArrayLike(value);
		if (arrayLike !== null) {
			const head = Array.from(arrayLike.slice(0, 4), (v) => display(v)).join(', ');
			return arrayLike.length > 4
				? `[${head}, …] (${arrayLike.length})`
				: `[${head}] (${arrayLike.length})`;
		}
		try {
			return JSON.stringify(value, (_k, v: unknown) => (typeof v === 'bigint' ? v.toString() : v));
		} catch {
			return String(value);
		}
	}

	/** A typed array or an Arrow vector as something to slice; null for any other value. */
	function toArrayLike(
		value: unknown,
	): { length: number; slice(a: number, b: number): unknown[] } | null {
		if (ArrayBuffer.isView(value) && !(value instanceof DataView)) {
			const typed = value as unknown as {
				length: number;
				slice(a: number, b: number): ArrayLike<unknown>;
			};
			return { length: typed.length, slice: (a, b) => Array.from(typed.slice(a, b)) };
		}
		if (Array.isArray(value)) {
			return { length: value.length, slice: (a, b) => value.slice(a, b) };
		}
		const vec = value as { length?: unknown; toArray?: unknown; get?: unknown };
		if (
			typeof vec === 'object' &&
			typeof vec.length === 'number' &&
			typeof vec.get === 'function' &&
			typeof vec.toArray === 'function'
		) {
			const v = vec as { length: number; get(i: number): unknown };
			return {
				length: v.length,
				slice: (a, b) => Array.from({ length: Math.min(b, v.length) - a }, (_, i) => v.get(a + i)),
			};
		}
		return null;
	}

	let pagination = $state<PaginationState>({ pageIndex: 0, pageSize: 10 });

	const columns = $derived(
		fields.map((f): ColumnDef<Row> => ({
			id: f.name,
			accessorFn: (r) => r[f.name],
			header: () => renderSnippet(headerCell, f),
			cell: ({ row }) => renderSnippet(valueCell, row.original[f.name]),
		})),
	);

	// One array for as long as no rows are held: the grid returns to its first page at each new one, and a new one at each
	// read would never let it settle.
	const held = $derived(rows ?? []);
	const grid = createSvelteTable({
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

{#snippet headerCell(f: Column)}
	<span class="font-mono text-xs">{f.name} <span class="text-muted-foreground">{f.type}</span></span
	>
{/snippet}
{#snippet valueCell(value: unknown)}
	{#if value instanceof Uint8Array}
		<Badge variant="secondary" class="font-mono">&lt;blob {formatBytes(value.byteLength)}&gt;</Badge
		>
	{:else}
		<span class="inline-block max-w-[260px] truncate align-bottom font-mono text-sm"
			>{display(value)}</span
		>
	{/if}
{/snippet}

<section aria-labelledby="preview-heading">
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
			<Field.Root label="Preview row limit" inline>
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
			<DataTable
				table={grid}
				{loading}
				emptyMessage={choice.version === undefined
					? 'No rows — the table is empty at its current version.'
					: `No rows — the table is empty at v${choice.version}.`}
			/>
		{/if}
	{/if}
</section>
