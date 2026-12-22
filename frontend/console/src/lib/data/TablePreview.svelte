<script lang="ts">
	import { resolve } from '$app/paths';
	// The Preview tab: a table's first rows. Key it by the table, or the limit typed carries over to the next one.
	import {
		createSvelteTable,
		DataTable,
		getCoreRowModel,
		getPaginationRowModel,
		renderSnippet,
		type ColumnDef,
		type PaginationState,
	} from '@ui-kit/core/data-table';
	import { RefreshCw, ShieldAlert } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import * as Empty from '@ui-kit/core/empty';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { formatBytes } from '@ui-kit/core/utils';
	import { page } from '$app/state';
	import { tableFromIPC } from 'apache-arrow';
	import { commitTick, liveRead } from '#lib/live/tick.svelte.ts';
	import { rowsThatFit } from '#lib/api/client.ts';
	import { queryTableRows } from './catalog';

	let { table }: { table: string } = $props();

	const DEFAULT_LIMIT = 50;
	const MAX_LIMIT = 500;

	type Column = { name: string; type: string };
	type Row = Record<string, unknown>;

	let limit = $state<number | null>(DEFAULT_LIMIT);
	let fields = $state<Column[]>([]);
	let rows = $state<Row[] | null>(null); // null while loading, and after a failure
	let lastStatus = $state(0);
	/** The catalog's own reason for refusing the read. */
	let refusal = $state('');
	/** How many rows were read where fewer fit than were asked for. */
	let fitted = $state<number | null>(null);
	let parseError = $state<string | null>(null);
	let loading = $state(true);

	const unauthorized = $derived(rows === null && !loading && lastStatus === 401);
	const denied = $derived(rows === null && !loading && lastStatus === 403);
	const failed = $derived(rows === null && !loading && parseError === null);
	const offline = $derived(failed && (lastStatus === 0 || lastStatus >= 500));
	const refused = $derived(failed && !unauthorized && !denied && !offline);

	async function load(): Promise<void> {
		const requested = table;
		const n = Math.min(Math.max(limit ?? DEFAULT_LIMIT, 1), MAX_LIMIT);
		loading = true;
		parseError = null;
		let res = await queryTableRows(requested, n);
		const fit = res.ok ? null : rowsThatFit(res);
		if (fit !== null && table === requested) res = await queryTableRows(requested, fit);
		if (table !== requested) return;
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

	liveRead(commitTick, () => load());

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
		<Badge variant="secondary" class="font-mono normal-case tracking-normal"
			>&lt;blob {formatBytes(value.byteLength)}&gt;</Badge
		>
	{:else}
		<span class="inline-block max-w-[260px] truncate align-bottom font-mono text-[0.8125rem]"
			>{display(value)}</span
		>
	{/if}
{/snippet}

<section aria-labelledby="preview-heading">
	<h2
		id="preview-heading"
		class="text-muted-foreground mb-2 text-[0.8125rem] tracking-wider uppercase"
	>
		Preview
	</h2>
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
		<Alert.Root variant="destructive">
			<RefreshCw />
			<Alert.Title
				>The catalog did not answer{lastStatus === 0 ? '' : ` (HTTP ${lastStatus})`}.</Alert.Title
			>
			<Alert.Description>
				<Button variant="outline" size="sm" disabled={loading} onclick={load}>Retry</Button>
			</Alert.Description>
		</Alert.Root>
	{:else if parseError}
		<Alert.Root variant="destructive">
			<Alert.Title>{parseError}</Alert.Title>
			<Alert.Description>
				<Button variant="outline" size="sm" disabled={loading} onclick={load}>Retry</Button>
			</Alert.Description>
		</Alert.Root>
	{:else}
		<div class="mb-2.5 flex items-end gap-2">
			<Field.Root label="Preview row limit" inline>
				{#snippet children(control)}
					<Input
						{...control}
						class="h-7 w-20 font-mono text-[0.8125rem]"
						type="number"
						min="1"
						max={MAX_LIMIT}
						bind:value={limit}
					/>
				{/snippet}
			</Field.Root>
			<Button variant="outline" size="sm" disabled={loading} onclick={load}
				>{loading ? '…' : 'Load'}</Button
			>
		</div>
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
				emptyMessage="No rows — the table is empty at its current version."
			/>
		{/if}
	{/if}
</section>
