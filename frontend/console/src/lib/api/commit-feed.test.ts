/**
 * The catalog's commit feed, as the console reads it: one row read as a commit, and the pulse that
 * follows the feed forward.
 *
 * The rows are the two worked examples of docs/COMMIT-EVENTS.md, as the catalog publishes them
 * (`lineage_envelope(...).as_wire()`, each facet's `_producer` and `_schemaURL` left out): a write under a
 * pipeline's run, and a rename (a dataset change, which names no run).
 */

import { describe, expect, it } from 'vitest';

import { commitPulse, readCommit, type CommitEntry } from './commit-feed';

const PRODUCER =
	'https://github.com/AI-Riksarkivet/rask/tree/main/services/catalog/src/catalog/core/lineage_emit.py';
const NAMESPACE = 'lance-namespace://lakehouse.example/api/catalog';

const WRITE: CommitEntry = {
	seq: 7101,
	event: {
		specversion: '1.0',
		datacontenttype: 'application/json',
		id: '0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a10@COMPLETE',
		source: PRODUCER,
		type: 'rask.lineage.run.complete.v1',
		subject: 'table:9e6d2c71-4f08-4b3a-a5e1-2d7c9b0f6e43',
		time: '2026-11-30T09:14:02.511204Z',
		dataschema: 'https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent',
		traceparent: '00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01',
		data: {
			eventType: 'COMPLETE',
			eventTime: '2026-11-30T09:14:02.511204+00:00',
			producer: PRODUCER,
			schemaURL: 'https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent',
			run: {
				runId: '0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a10',
				facets: {
					rask_lance: { operation: 'insert', version: 7, project: 'acme' },
					parent: {
						run: { runId: '0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a07' },
						job: { namespace: 'pipelines', name: 'nightly' },
					},
					rask_author: { name: 'dex~alice', sub: 'dex~alice' },
				},
			},
			job: { namespace: 'lance-catalog', name: 'insert.acme$silver$orders' },
			inputs: [
				{
					namespace: NAMESPACE,
					name: 'acme$bronze$orders',
					facets: {
						version: { datasetVersion: '12' },
						rask_lance: {
							tableUuid: '5b1f0c3e-2a44-4d6e-9f51-0c7a8e2d4b19',
							namespaceUuid: 'a4c2e8f0-7b13-4e59-8d2a-6f1b3c9e0d57',
						},
					},
				},
			],
			outputs: [
				{
					namespace: NAMESPACE,
					name: 'acme$silver$orders',
					facets: {
						version: { datasetVersion: '7' },
						rask_lance: {
							tableUuid: '9e6d2c71-4f08-4b3a-a5e1-2d7c9b0f6e43',
							namespaceUuid: 'c7e1a9d3-5b26-4f80-9c4e-1a8d6b2f0e75',
						},
					},
				},
			],
		},
	},
};

const RENAME: CommitEntry = {
	seq: 7102,
	event: {
		specversion: '1.0',
		datacontenttype: 'application/json',
		id: 'cc84d2fc-9a11-517d-a972-6864f63b8e96@COMPLETE',
		source: PRODUCER,
		type: 'rask.lineage.dataset.v1',
		subject: 'table:9e6d2c71-4f08-4b3a-a5e1-2d7c9b0f6e43',
		time: '2026-11-30T09:20:41.006118Z',
		dataschema: 'https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/DatasetEvent',
		data: {
			eventTime: '2026-11-30T09:20:41.006118+00:00',
			producer: PRODUCER,
			schemaURL: 'https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/DatasetEvent',
			dataset: {
				namespace: NAMESPACE,
				name: 'acme$silver$orders_v2',
				facets: {
					lifecycleStateChange: {
						lifecycleStateChange: 'RENAME',
						previousIdentifier: { namespace: NAMESPACE, name: 'acme$silver$orders' },
					},
					rask_lance: {
						tableUuid: '9e6d2c71-4f08-4b3a-a5e1-2d7c9b0f6e43',
						namespaceUuid: 'c7e1a9d3-5b26-4f80-9c4e-1a8d6b2f0e75',
						operation: 'rename_table',
						project: 'acme',
					},
					rask_author: { name: 'dex~alice', sub: 'dex~alice' },
				},
			},
		},
	},
};

describe('a commit read off the feed', () => {
	it('names a write’s run, what it did, the table it wrote and its verified author', () => {
		expect(readCommit(WRITE)).toEqual({
			seq: 7101,
			id: '0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a10@COMPLETE',
			at: '2026-11-30T09:14:02.511204Z',
			state: 'COMPLETE',
			job: 'lance-catalog/insert.acme$silver$orders',
			operation: 'insert',
			tables: ['acme$silver$orders'],
			author: 'dex~alice',
			renamedFrom: null,
		});
	});

	it('reads a dataset change off its dataset, with no run and no job, and a rename’s old name', () => {
		expect(readCommit(RENAME)).toEqual({
			seq: 7102,
			id: 'cc84d2fc-9a11-517d-a972-6864f63b8e96@COMPLETE',
			at: '2026-11-30T09:20:41.006118Z',
			state: null,
			job: null,
			operation: 'rename_table',
			tables: ['acme$silver$orders_v2'],
			author: 'dex~alice',
			renamedFrom: 'acme$silver$orders',
		});
	});

	it('lists a row that is no envelope by its position, naming nothing', () => {
		expect(readCommit({ seq: 9, event: { type: 'rask.lineage.run.complete.v1' } })).toEqual({
			seq: 9,
			id: null,
			at: null,
			state: null,
			job: null,
			operation: 'event',
			tables: [],
			author: null,
			renamedFrom: null,
		});
	});
});

interface Page {
	events: CommitEntry[];
	cursor: number;
	reset: boolean;
}

/**
 * A feed that answers each request from a script, recording what each one asked. The pulse never
 * ends and swallows a failed read by design, so the wait between polls throws once the script is
 * used up: a pulse that asks more than the script holds fails its test instead of spinning.
 */
function scripted(answers: (Page | 'offline' | 401)[]) {
	const asked: string[] = [];
	const fetch = async (input: string): Promise<Response> => {
		asked.push(input);
		const answer = answers.shift();
		if (answer === undefined || answer === 'offline') throw new TypeError('fetch failed');
		if (answer === 401) return new Response('{}', { status: 401 });
		return Response.json(answer);
	};
	const sleep = async (): Promise<void> => {
		if (answers.length === 0) throw new Error('the pulse polled past its script');
	};
	return { asked, pulse: commitPulse({ catalogApi: '/api/catalog', fetch, sleep }) };
}

const FEED = '/api/catalog/management/v1/commit-events';
/** The request for the stream's head: no `since`, one message. */
const HEAD = `${FEED}?limit=1`;
/** The request for what lies after `since`. */
const after = (since: number) => `${FEED}?since=${since}&limit=100`;
const page = (cursor: number, events: CommitEntry[] = [], reset = false): Page => ({
	events,
	cursor,
	reset,
});

describe('the commit pulse', () => {
	it('settles at the head, then asks only what lies after its cursor and pulses once a burst', async () => {
		const { asked, pulse } = scripted([
			page(5131, [WRITE]),
			// Commits the caller may not see: the cursor passes them and nothing pulses.
			page(5620),
			page(5700, [RENAME]),
			page(5745),
		]);

		expect((await pulse.next()).value).toEqual({ generation: 0 });
		// One visible commit among a burst is one pulse, at the head the burst reached.
		expect((await pulse.next()).value).toEqual({ generation: 1 });
		expect(asked).toEqual([HEAD, after(5131), after(5620), HEAD]);
	});

	it('starts again from the head and pulses when the stream no longer holds what followed its cursor', async () => {
		const { asked, pulse } = scripted([page(40), page(40, [], true), page(40), page(41)]);

		await pulse.next();
		expect((await pulse.next()).value).toEqual({ generation: 1 });
		expect(asked).toEqual([HEAD, after(40), HEAD]);
	});

	it('does not tick or end when a read fails, and settles on the first that answers', async () => {
		const { asked, pulse } = scripted(['offline', 401, page(0)]);

		// An empty stream answers 0, which settles the consumers as any head does.
		expect((await pulse.next()).value).toEqual({ generation: 0 });
		expect(asked).toEqual([HEAD, HEAD, HEAD]);
	});

	it('asks the head again while it answers 0, and never follows from 0, which reads from the oldest', async () => {
		const { asked, pulse } = scripted([
			page(0),
			page(0, [WRITE]),
			page(0),
			page(0, [WRITE]),
			page(0),
		]);

		expect((await pulse.next()).value).toEqual({ generation: 0 });
		await expect(pulse.next()).rejects.toThrow('the pulse polled past its script');
		expect(asked).toEqual([HEAD, HEAD, HEAD, HEAD, HEAD]);
	});

	it('stands at the visible commit when the head cannot be read after it', async () => {
		const { asked, pulse } = scripted([page(10), page(12, [WRITE]), 'offline', page(12)]);

		await pulse.next();
		expect((await pulse.next()).value).toEqual({ generation: 1 });
		await pulse.next().catch(() => undefined);
		expect(asked).toEqual([HEAD, after(10), HEAD, after(12)]);
	});
});
