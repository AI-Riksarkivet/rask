/** Where a project's tables are: the namespaces that hold them, found from the counts of its warehouses. */
import type { ApiFailure, ApiResult } from '#lib/api/client.ts';

/** What lies beneath a place at any depth. The totals count also what the reader may not see, and `children` does not. */
export type Counts = {
	tables: number;
	namespaces: number;
	children: { namespace: string; tables: number; namespaces: number }[];
};

export type TablePlace = {
	id: string;
	tables: number;
	/** The count may hold tables of namespaces beneath this one. */
	beneath: boolean;
};

export type TablePlaces = {
	/** Most tables first. */
	places: TablePlace[];
	/** The namespaces without a table, each standing for those beneath it. */
	empty: string[];
	/** Every table counted, seen by the reader or not. */
	tables: number;
	/** Those of `tables` that lie in namespaces the reader may not see. */
	unseen: number;
	/** The warehouses whose tables are not in `tables`. */
	unread: { warehouse: string; failure: ApiFailure | null }[];
	/** The counts that failed, for the data layer, which looks for one that got no answer. */
	failed: readonly ApiFailure[];
};

/** The catalog reads its whole index of namespaces for each count, so a page asks for no more than this. */
const MOST_COUNTS = 12;

const sum = (numbers: readonly number[]): number => numbers.reduce((all, n) => all + n, 0);

/** Counts the warehouses first, then goes down where most tables are, for {@link MOST_COUNTS} counts in all. */
export async function tablePlaces(
	warehouses: readonly string[],
	count: (place: { warehouse: string; namespace?: string }) => Promise<ApiResult<Counts>>,
): Promise<TablePlaces> {
	const places: TablePlace[] = [];
	const empty: string[] = [];
	const failed: ApiFailure[] = [];
	const ask = async (place: Parameters<typeof count>[0]): Promise<ApiResult<Counts>> => {
		const answer = await count(place);
		if (!answer.ok) failed.push(answer);
		return answer;
	};
	let open: { warehouse: string; id: string; tables: number }[] = [];
	const visit = (warehouse: string, children: Counts['children']): void => {
		for (const { namespace: id, tables, namespaces } of children) {
			if (tables === 0) empty.push(id);
			else if (namespaces === 0) places.push({ id, tables, beneath: false });
			else open.push({ warehouse, id, tables });
		}
	};

	const asked = warehouses.slice(0, MOST_COUNTS);
	const unread: TablePlaces['unread'] = warehouses
		.slice(MOST_COUNTS)
		.map((warehouse) => ({ warehouse, failure: null }));
	let [total, unseen] = [0, 0];
	const counted = await Promise.all(asked.map((warehouse) => ask({ warehouse })));
	for (const [i, warehouse] of asked.entries()) {
		const answer = counted[i];
		if (!answer?.ok) {
			unread.push({ warehouse, failure: answer ?? null });
			continue;
		}
		const { tables, children } = answer.data;
		total += tables;
		unseen += tables - sum(children.map((c) => c.tables));
		visit(warehouse, children);
	}

	let left = MOST_COUNTS - asked.length;
	while (open.length > 0 && left > 0) {
		const most = open.toSorted((a, b) => b.tables - a.tables);
		const next = most.slice(0, left);
		open = most.slice(left);
		left -= next.length;
		// oxlint-disable-next-line no-await-in-loop -- each level is known once the one above it is read
		const answers = await Promise.all(
			next.map(({ warehouse, id }) => ask({ warehouse, namespace: id })),
		);
		for (const [i, { warehouse, id, tables }] of next.entries()) {
			const answer = answers[i];
			if (!answer?.ok) {
				places.push({ id, tables, beneath: true });
				continue;
			}
			const { children, namespaces } = answer.data;
			const own = answer.data.tables - sum(children.map((c) => c.tables));
			const seen = sum(children.map((c) => 1 + c.namespaces));
			if (own > 0) places.push({ id, tables: own, beneath: seen < namespaces });
			visit(warehouse, children);
		}
	}
	places.push(...open.map(({ id, tables }) => ({ id, tables, beneath: true })));
	return {
		places: places.toSorted((a, b) => b.tables - a.tables || a.id.localeCompare(b.id)),
		empty: empty.toSorted((a, b) => a.localeCompare(b)),
		tables: total,
		unseen,
		unread,
		failed,
	};
}
