<script lang="ts">
	import { resolve } from '$app/paths';
	// The table-detail PREVIEW tab (goal cond 5): the first N rows through the explicit POST catalog door
	// route onto the catalog's /query (Arrow-IPC file), parsed browser-side with apache-arrow and
	// rendered as a typed grid on the design system's DataTable. Blob cells render an honest
	// "<blob 2 KiB>" badge (never megabytes of base64 soup); vector/list cells truncate with their
	// length stated. Empty, denied, signed-out, offline and parse-drift states are all explicit.
	import {
		createSvelteTable,
		DataTable,
		getCoreRowModel,
		getPaginationRowModel,
		renderSnippet,
		type ColumnDef,
		type PaginationState,
	} from '@riksarkivet/ui/data-table';
	import { RefreshCw, ShieldAlert } from '@lucide/svelte';
	import { Button } from '@riksarkivet/ui/button';
	import * as Alert from '@riksarkivet/ui/alert';
	import { Badge } from '@riksarkivet/ui/badge';
	import * as Empty from '@riksarkivet/ui/empty';
	import * as Field from '@riksarkivet/ui/field';
	import { Input } from '@riksarkivet/ui/input';
	import { formatBytes } from '@riksarkivet/ui/utils';
	import { page } from '$app/state';
	import { tableFromIPC } from 'apache-arrow';
	import { commitTick, liveRead } from '#lib/live/tick.svelte.ts';
	import { queryTableRows } from './catalog';

	let { table }: { table: string } = $props();

	const DEFAULT_LIMIT = 50;
	const MAX_LIMIT = 500;

	type Column = { name: string; type: string };
	type Row = Record<string, unknown>;

	let limit = $state<number | null>(DEFAULT_LIMIT);
	let fields = $state<Column[]>([]);
	let rows = $state<Row[] | null>(null); // null = not loaded yet (loading or failed)
	let lastStatus = $state(0);
	let parseError = $state<string | null>(null);
	let loading = $state(true);

	const unauthorized = $derived(rows === null && !loading && lastStatus === 401);
	const denied = $derived(rows === null && !loading && lastStatus === 403);
	const offline = $derived(
		rows === null && !loading && parseError === null && ![200, 401, 403].includes(lastStatus),
	);

	async function load(): Promise<void> {
		// Latest-wins: the route reuses this instance across table navigation — drop a stale response.
		const requested = table;
		const n = Math.min(Math.max(limit ?? DEFAULT_LIMIT, 1), MAX_LIMIT);
		loading = true;
		parseError = null;
		const res = await queryTableRows(requested, n);
		if (table !== requested) return;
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
				// a body that is not the Arrow-IPC file the contract promises — surfaced, never guessed at
				rows = null;
				parseError = `preview response is not readable Arrow IPC: ${String(err)}`;
			}
		} else {
			rows = null;
			lastStatus = res.status;
		}
		loading = false;
	}

	// The first read, and a re-read on every advance of the ONE shared `commitFeed` (#73): a preview read
	// once would keep showing rows a compaction, a pipeline's write or anyone else's commit has replaced,
	// silently, because a stale table looks exactly like a fresh one. A cursor tick is not a table change,
	// so it re-reads at the limit the person typed. The parent keys this component by table, so a
	// navigation remounts it with the default limit and no rows; `load()` still drops a stale response.
	liveRead(commitTick, () => load());

	/** Human form of one Arrow cell value. BigInt (int64), Date (timestamps) and typed-array /
	 * arrow-Vector cells (embeddings, lists) all reach here — a vector prints its first few
	 * elements plus its true length instead of flooding the grid. */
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

	/** Typed arrays (Float32Array vectors) and arrow Vectors (list cells) → a sliceable view. */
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

	const grid = createSvelteTable({
		get data() {
			return rows ?? [];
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
		<!-- an honest size badge — the bytes are opaque; the Blob-preview section renders images -->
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
			<Alert.Title>The catalog did not answer (HTTP {lastStatus}).</Alert.Title>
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
		<DataTable
			table={grid}
			{loading}
			emptyMessage="No rows — the table is empty at its current version."
		/>
	{/if}
</section>
