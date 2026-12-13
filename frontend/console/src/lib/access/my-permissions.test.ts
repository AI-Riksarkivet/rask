import { describe, expect, it } from 'vitest';

import { NAMES_PER_CALL, PAIRS_PER_CALL, planCalls, type PermissionItem } from './my-permissions';

const namespace = (i: number): PermissionItem => ({
	kind: 'namespace',
	id: `wh$ns${i}`,
	relations: ['can_delete'],
});

describe('planCalls', () => {
	it('asks a page of rows in one call', () => {
		const page = Array.from({ length: 10 }, (_, i) => namespace(i));
		expect(planCalls(page)).toEqual([page]);
	});

	it('starts a new call before 100 names or 1000 pairs, each visibility counted', () => {
		const names = Array.from({ length: NAMES_PER_CALL + 1 }, (_, i) => namespace(i));
		expect(planCalls(names).map((c) => c.length)).toEqual([NAMES_PER_CALL, 1]);

		// A warehouse is asked by id, so only pairs bound it: 9 relations and its visibility, 10 a call.
		const relations = Array.from({ length: 9 }, (_, i) => `can_r${i}`);
		const warehouses = Array.from({ length: PAIRS_PER_CALL / 10 + 1 }, (_, i) => ({
			kind: 'warehouse' as const,
			id: `wh${i}`,
			relations,
		}));
		expect(planCalls(warehouses).map((c) => c.length)).toEqual([PAIRS_PER_CALL / 10, 1]);
	});
});
