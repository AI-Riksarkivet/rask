import { afterEach, describe, expect, it } from 'vitest';

import { tableFromJSON, Type } from 'apache-arrow';

import { createTableWithRows } from './catalog';
import { parseJsonRows, rowsToTable } from './json-rows';

const realFetch = globalThis.fetch;
afterEach(() => {
	globalThis.fetch = realFetch;
});

function captureFetch(): { seen: { url: string; init: RequestInit }[] } {
	const seen: { url: string; init: RequestInit }[] = [];
	globalThis.fetch = ((url: string, init: RequestInit) => {
		seen.push({ url, init });
		return Promise.resolve(
			new Response('{"version":1}', {
				status: 200,
				headers: { 'content-type': 'application/json' },
			}),
		);
	}) as unknown as typeof fetch;
	return { seen };
}

describe('createTableWithRows', () => {
	it("posts the Arrow bytes to the catalog create door under the write's key", async () => {
		const { seen } = captureFetch();
		const arrow = new Uint8Array([1, 2, 3]);

		const key = '6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f60';

		const res = await createTableWithRows({ table: 'acme-bronze$docs', arrow, key });

		expect(res.ok).toBe(true);
		const [call] = seen;
		if (call === undefined) throw new Error('createTableWithRows made no request');

		expect(call.url).toBe('/api/catalog/v1/table/acme-bronze%24docs/create');
		expect(call.init.method).toBe('POST');
		expect(new Headers(call.init.headers).get('content-type')).toBe(
			'application/vnd.apache.arrow.stream',
		);
		expect(Array.from(call.init.body as Uint8Array)).toEqual([1, 2, 3]);
		expect(new Headers(call.init.headers).get('idempotency-key')).toBe(key);
	});

	it('surfaces an upstream refusal instead of flattening it', async () => {
		globalThis.fetch = (() =>
			Promise.resolve(
				new Response('{"detail":"no"}', {
					status: 403,
					headers: { 'content-type': 'application/json' },
				}),
			)) as unknown as typeof fetch;

		const res = await createTableWithRows({
			table: 'acme-bronze$docs',
			arrow: new Uint8Array([1]),
			key: '6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f61',
		});

		expect(res).toEqual({ ok: false, status: 403, detail: 'no' });
	});
});

describe('rowsToTable', () => {
	const typeOf = (rows: Record<string, unknown>[], column: string) =>
		rowsToTable(rows).schema.fields.find((f) => f.name === column)?.typeId;

	it('reads a column of whole JSON numbers as Int64, nulls kept', () => {
		const table = rowsToTable([{ id: 1 }, { id: null }, { id: 3 }]);
		expect(table.schema.fields[0]?.typeId).toBe(Type.Int);
		expect(Array.from(table.getChild('id')?.toArray() ?? [])).toEqual([1n, 0n, 3n]);
		expect(table.getChild('id')?.nullCount).toBe(1);
	});

	it('keeps Float64 once any value has a fraction or leaves the safe range', () => {
		expect(typeOf([{ x: 1 }, { x: 1.5 }], 'x')).toBe(Type.Float);
		expect(typeOf([{ x: 2 ** 60 }], 'x')).toBe(Type.Float);
	});

	it('leaves every other column to apache-arrow inference', () => {
		const rows = [{ name: 'a', ok: true, x: 0.5 }];
		expect(String(rowsToTable(rows).schema.fields.map((f) => f.type))).toBe(
			String(tableFromJSON(rows).schema.fields.map((f) => f.type)),
		);
	});
});

describe('parseJsonRows', () => {
	it('takes a non-empty array of objects, and says why anything else is not rows', () => {
		expect(parseJsonRows('[{"id": 1}]')).toEqual({ ok: true, rows: [{ id: 1 }] });
		expect(parseJsonRows('[1, 2]').ok).toBe(false);
		expect(parseJsonRows('[]').ok).toBe(false);
		expect(parseJsonRows('{').ok).toBe(false);
	});
});
