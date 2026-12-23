import { expect, it } from 'vitest';
import type { ApiResult } from '#lib/api/client.ts';
import { tablePlaces, type Counts } from './table-places.ts';

const answer = (tables: number, children: [string, number, number][] = []): ApiResult<Counts> => ({
	ok: true,
	data: {
		tables,
		namespaces: children.reduce((all, [, , beneath]) => all + 1 + beneath, 0),
		children: children.map(([namespace, held, namespaces]) => ({
			namespace,
			tables: held,
			namespaces,
		})),
	},
});
const DOWN: ApiResult<Counts> = { ok: false, status: 503, detail: 'down' };

it('goes down where most tables are, and past twelve counts a namespace stands for those beneath it', async () => {
	// Thirteen namespaces with one more beneath each, of which `w$n0` holds the most tables.
	const names = Array.from({ length: 13 }, (_, i) => `w$n${i}`);
	const asked: string[] = [];
	const found = await tablePlaces(['w'], ({ namespace }) => {
		asked.push(namespace ?? 'w');
		if (namespace === undefined)
			return Promise.resolve(
				answer(
					130,
					names.map((name, i) => [name, 20 - i, 1]),
				),
			);
		if (namespace === 'w$n1') return Promise.resolve(DOWN);
		return Promise.resolve(answer(20 - Number(namespace.slice(3)), [[`${namespace}$in`, 1, 0]]));
	});
	expect(asked).toEqual(['w', ...names.slice(0, 11)]);
	expect(found.places.filter(({ beneath }) => beneath)).toEqual([
		{ id: 'w$n1', tables: 19, beneath: true },
		{ id: 'w$n11', tables: 9, beneath: true },
		{ id: 'w$n12', tables: 8, beneath: true },
	]);
	expect(found.places[0]).toEqual({ id: 'w$n0', tables: 19, beneath: false });
});

it('names each warehouse it could not count or did not ask for, and leaves its tables out of the total', async () => {
	const warehouses = Array.from({ length: 13 }, (_, i) => `w${i}`);
	const found = await tablePlaces(warehouses, ({ warehouse }) =>
		Promise.resolve(warehouse === 'w0' ? DOWN : answer(1, [[`${warehouse}$n`, 1, 0]])),
	);
	expect(found.tables).toBe(11);
	expect(found.unread).toEqual([
		{ warehouse: 'w12', failure: null },
		{ warehouse: 'w0', failure: DOWN },
	]);
});
