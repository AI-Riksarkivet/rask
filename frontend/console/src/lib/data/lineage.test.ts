import { describe, expect, it } from 'vitest';

import { lineageGraph, type TableLineage } from './lineage';

const ROOT = 'u-root';
const href = (name: string): string => `/catalog/tables/${encodeURIComponent(name)}`;
const runHref = (name: string, version: number, branch: string | null): string =>
	`${href(name)}@${version}${branch ? `@${branch}` : ''}`;

function answer(
	direction: TableLineage['direction'],
	tables: TableLineage['tables'],
	links: TableLineage['links'],
): TableLineage {
	return {
		table: 'acme$silver$t',
		uuid: ROOT,
		direction,
		depth: 20,
		tables,
		links,
		complete: true,
	};
}

const COMMIT = {
	version: 4,
	committed_at: '2026-12-01T10:00:00Z',
	job: 'clean',
	operation: 'Append',
	run_id: 'run-1',
	author: 'user:alice',
};

describe('lineageGraph', () => {
	it('places what the table was written from left of it and what was written from it right, each edge from input to output with its commit', () => {
		const up = answer(
			'upstream',
			[{ uuid: 'u-a', name: 'acme$bronze$a', standing: true, depth: 1, via_hidden: false }],
			[{ output: ROOT, input: 'u-a', commit: COMMIT }],
		);
		const down = answer(
			'downstream',
			[{ uuid: 'u-b', name: 'acme$gold$b', standing: true, depth: 1, via_hidden: false }],
			[{ output: 'u-b', input: ROOT, commit: { ...COMMIT, job: null } }],
		);

		const { nodes, edges } = lineageGraph(up, down, href, runHref);

		const x = (id: string) => nodes.find((n) => n.id === id)?.position.x ?? NaN;
		expect(x('u-a')).toBeLessThan(x(ROOT));
		expect(x(ROOT)).toBeLessThan(x('u-b'));
		expect(nodes.find((n) => n.id === ROOT)?.data).toMatchObject({ focus: true });
		expect(nodes.find((n) => n.id === ROOT)?.data.href).toBeUndefined();
		expect(nodes.find((n) => n.id === 'u-a')?.data.href).toBe('/catalog/tables/acme%24bronze%24a');
		// Each label opens its commit on the table it wrote.
		expect(
			edges.map((e) => [e.source, e.target, e.data?.step, e.data?.run, e.data?.runHref]),
		).toEqual([
			['u-a', ROOT, 'clean', 'run-1', '/catalog/tables/acme%24silver%24t@4'],
			// No job named: the step is the commit's operation.
			[ROOT, 'u-b', 'Append', 'run-1', '/catalog/tables/acme%24gold%24b@4'],
		]);
	});

	it('joins a table reached only through a hidden one to the page’s table by a broken edge, in a band below the tables seen', () => {
		const up = answer(
			'upstream',
			[{ uuid: 'u-far', name: 'acme$raw$far', standing: true, depth: null, via_hidden: true }],
			[],
		);

		const { nodes, edges } = lineageGraph(up, null, href, runHref);

		expect(nodes.map((n) => n.id).sort()).toEqual(['u-far', ROOT].sort());
		expect(edges).toHaveLength(1);
		expect(edges[0]).toMatchObject({ source: 'u-far', target: ROOT, data: { broken: true } });
		expect(nodes.find((n) => n.id === 'u-far')?.data.viaHidden).toBe(true);
		const at = (id: string) => nodes.find((n) => n.id === id)?.position ?? { x: NaN, y: NaN };
		expect(at('u-far').x).toBeLessThan(at(ROOT).x);
		expect(at('u-far').y).toBeGreaterThan(at(ROOT).y);
	});

	it('draws no broken edge for a hidden-path table a visible link already leads towards the page’s table', () => {
		const down = answer(
			'downstream',
			[
				{ uuid: 'u-near', name: 'acme$gold$near', standing: true, depth: null, via_hidden: true },
				{ uuid: 'u-next', name: 'acme$gold$next', standing: true, depth: null, via_hidden: true },
			],
			[{ output: 'u-next', input: 'u-near', commit: COMMIT }],
		);

		const { nodes, edges } = lineageGraph(null, down, href, runHref);

		expect(edges.filter((e) => e.data?.broken).map((e) => [e.source, e.target])).toEqual([
			[ROOT, 'u-near'],
		]);
		const x = (id: string) => nodes.find((n) => n.id === id)?.position.x ?? NaN;
		expect(x('u-near')).toBeLessThan(x('u-next'));
	});

	it('gives a ring of hidden-path tables that lead only to one another a broken edge, so none floats', () => {
		const up = answer(
			'upstream',
			[
				{ uuid: 'u-p', name: 'acme$raw$p', standing: true, depth: null, via_hidden: true },
				{ uuid: 'u-q', name: 'acme$raw$q', standing: true, depth: null, via_hidden: true },
			],
			[
				{ output: 'u-p', input: 'u-q', commit: COMMIT },
				{ output: 'u-q', input: 'u-p', commit: COMMIT },
			],
		);

		const { edges } = lineageGraph(up, null, href, runHref);

		expect(edges.filter((e) => e.data?.broken)).toHaveLength(1);
	});

	it('links no table that no longer stands, and marks a clone’s link that no commit declares', () => {
		const up = answer(
			'upstream',
			[{ uuid: 'u-gone', name: 'acme$bronze$gone', standing: false, depth: 1, via_hidden: false }],
			[{ output: ROOT, input: 'u-gone', commit: null }],
		);

		const { nodes, edges } = lineageGraph(up, null, href, runHref);

		expect(nodes.find((n) => n.id === 'u-gone')?.data).toMatchObject({ standing: false });
		expect(nodes.find((n) => n.id === 'u-gone')?.data.href).toBeUndefined();
		expect(edges[0]?.data).toMatchObject({ clone: true, broken: false, run: null });
	});

	it('draws nothing when neither door answered', () => {
		expect(lineageGraph(null, null, href, runHref)).toEqual({ nodes: [], edges: [] });
	});
});
