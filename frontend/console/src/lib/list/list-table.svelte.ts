import {
	createSvelteTable,
	getCoreRowModel,
	getFilteredRowModel,
	getPaginationRowModel,
	getSortedRowModel,
	type ColumnDef,
	type Table,
} from '@ui-kit/core/data-table';
import type { ListView } from './list-view.svelte.ts';

type Updater<T> = T | ((before: T) => T);
const after = <T>(updater: Updater<T>, before: T): T =>
	updater instanceof Function ? updater(before) : updater;

/** The table of a list whose search, sort and page `view` holds. Make it while a component starts. */
export function listTable<Row>({
	view,
	rows,
	columns,
	searched = () => true,
}: {
	view: ListView;
	rows: () => Row[];
	columns: () => ColumnDef<Row>[];
	/** False where the rows are already what the search found. */
	searched?: () => boolean;
}): Table<Row> {
	const table: Table<Row> = createSvelteTable({
		get data() {
			return rows();
		},
		get columns() {
			return columns();
		},
		state: {
			get sorting() {
				return view.sorting;
			},
			get globalFilter() {
				return searched() ? view.q : '';
			},
			// Never past the last page. `getPrePaginationRowModel` does not read the pagination, so this is no cycle.
			get pagination() {
				const { pageIndex, pageSize } = view.pagination;
				const last = Math.ceil(table.getPrePaginationRowModel().rows.length / pageSize) - 1;
				return { pageIndex: Math.min(pageIndex, Math.max(0, last)), pageSize };
			},
		},
		// Whatever is read for a row changes `data`, which would otherwise send the reader back to the first page.
		autoResetPageIndex: false,
		onSortingChange: (updater) => view.sort(after(updater, view.sorting)),
		onPaginationChange: (updater) => view.turn(after(updater, table.getState().pagination)),
		getCoreRowModel: getCoreRowModel(),
		getSortedRowModel: getSortedRowModel(),
		getFilteredRowModel: getFilteredRowModel(),
		getPaginationRowModel: getPaginationRowModel(),
	});
	return table;
}
