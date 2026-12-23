import { describe, expect, it } from 'vitest';

import {
	lineageOf,
	summaryOf,
	within,
	type LineageDrawing,
	type LinkCommit,
	type TableLineage,
} from './lineage';

const ROOT = 'orders';

/** A table whose uuid is its name, `depth` steps away; one that only a table not shown leads to has none. */
const table = (uuid: string, depth: number | null, standing = true) => ({
	uuid,
	name: `acme$silver$${uuid}`,
	standing,
	depth,
	via_hidden: depth === null,
});

const by = (job: string | null, version: number, author = 'dex~alice'): LinkCommit => ({
	version,
	committed_at: `2026-12-${String(version).padStart(2, '0')}T10:00:00Z`,
	author,
	job,
	job_namespace: job === null ? null : 'pipelines',
});

const link = (input: string, output: string, commit: LinkCommit | null) => ({
	input,
	output,
	commit,
});

const answer = (
	direction: TableLineage['direction'],
	tables: TableLineage['tables'],
	links: TableLineage['links'],
): TableLineage => ({
	table: `acme$silver$${ROOT}`,
	uuid: ROOT,
	direction,
	depth: 20,
	tables,
	links,
	complete: true,
});

/** Each arrow as `from > to` with what it says. A job is named with the tables it wrote, which tells two apart. */
function arrows({ jobs, arrows: drawn }: LineageDrawing): string[] {
	const names = new Map(
		jobs.map(({ id, job, wrote }) => [id, `[${job ?? 'unnamed'} into ${[...wrote.keys()]}]`]),
	);
	const named = (id: string): string => names.get(id) ?? id;
	return drawn
		.map(({ source, target, says, back }) => {
			const words = says === null || typeof says === 'string' ? says : `v${says.commit.version}`;
			return `${named(source)} > ${named(target)}${words ? `: ${words}` : ''}${back ? ' (back)' : ''}`;
		})
		.toSorted();
}

describe('a table’s lineage', () => {
	it('runs from what was read through each job, once, to what it wrote, as far as asked', () => {
		const up = answer(
			'upstream',
			[table('lines', 1), table('people', 1), table('raw', 2), table('dump', 3)],
			[
				// Two versions of one table by one job, each reading another table.
				link('lines', ROOT, by('clean', 4)),
				link('people', ROOT, by('clean', 6)),
				// One job that wrote two tables from the same one.
				link('raw', 'lines', by('split', 2)),
				link('raw', 'people', by('split', 3)),
				link('dump', 'raw', by('load', 1)),
			],
		);
		const down = answer(
			'downstream',
			[table('report', 1), table('extract', 1)],
			[link(ROOT, 'report', by(null, 7)), link(ROOT, 'extract', by(null, 8))],
		);

		const lineage = lineageOf(up, down)!;

		const oneStep = [
			'[clean into orders] > orders: v6',
			// Two writes that name no job are not known to be one piece of work.
			'[unnamed into extract] > extract: v8',
			'[unnamed into report] > report: v7',
			'lines > [clean into orders]',
			'orders > [unnamed into extract]',
			'orders > [unnamed into report]',
			'people > [clean into orders]',
		];
		const twoSteps = [
			...oneStep,
			'[split into lines,people] > lines: v2',
			'[split into lines,people] > people: v3',
			'raw > [split into lines,people]',
		];
		expect(arrows(within(lineage, 1))).toEqual(oneStep.toSorted());
		expect(arrows(within(lineage, 2))).toEqual(twoSteps.toSorted());
		expect(arrows(within(lineage, Infinity))).toEqual(
			[...twoSteps, '[load into raw] > raw: v1', 'dump > [load into raw]'].toSorted(),
		);
		expect(within(lineage, 1).tables.map(({ uuid }) => uuid)).toEqual([
			'extract',
			'lines',
			ROOT,
			'people',
			'report',
		]);
		expect(lineage.steps).toBe(3);
		expect(summaryOf(lineage)).toEqual({
			sources: 2,
			readItself: false,
			cloneOf: null,
			jobs: ['clean'],
			someUnnamed: false,
			last: '2026-12-06T10:00:00Z',
			written: 2,
		});
	});

	it('joins a table that only a hidden one leads to by a broken line, and by none where a visible link leads there', () => {
		const up = answer(
			'upstream',
			[table('far', null), table('ring-a', null), table('ring-b', null)],
			[link('ring-b', 'ring-a', by('spin', 1)), link('ring-a', 'ring-b', by('spin', 2))],
		);
		const down = answer(
			'downstream',
			[table('near', null), table('next', null)],
			[link('near', 'next', by('sum', 3))],
		);

		const lineage = lineageOf(up, down)!;

		const broken = arrows(within(lineage, Infinity)).filter((arrow) => arrow.endsWith(': apart'));
		// The ring leads only to itself, and one line is enough for it not to float.
		expect(broken).toEqual([
			'far > orders: apart',
			'orders > near: apart',
			'ring-a > orders: apart',
		]);
		expect(arrows(within(lineage, 1))).toEqual([]);
	});

	it('leads a table that read its own earlier version back into the job that wrote it', () => {
		const up = answer(
			'upstream',
			[table('lines', 1)],
			[link(ROOT, ROOT, by('fold', 5)), link('lines', ROOT, by('fold', 5))],
		);

		const lineage = lineageOf(up, null)!;

		expect(arrows(within(lineage, 1))).toEqual([
			'[fold into orders] > orders: v5',
			'lines > [fold into orders]',
			'orders > [fold into orders] (back)',
		]);
		expect(summaryOf(lineage)).toMatchObject({ sources: 1, readItself: true, written: 0 });
	});

	it('joins a clone to each table whose files it reads with no job between, and names the one it was made of', () => {
		// The catalog links a clone of a clone to both, in no order that tells them apart.
		const up = answer(
			'upstream',
			[table('first', 1), table('second', 1, false)],
			[link('first', ROOT, null), link('second', ROOT, null), link('first', 'second', null)],
		);

		const lineage = lineageOf(up, null)!;

		expect(arrows(within(lineage, 1))).toEqual(['first > orders: clone', 'second > orders: clone']);
		expect(summaryOf(lineage)).toMatchObject({
			sources: 0,
			cloneOf: { uuid: 'second', standing: false },
			last: null,
		});
	});

	it('is nothing when neither side could be read', () => {
		expect(lineageOf(null, null)).toBeNull();
	});
});
