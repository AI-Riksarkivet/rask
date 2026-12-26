// The story as the catalog answers it, by "METHOD /path" for the mock catalog.

import {
	Float32,
	Int64,
	Table as ArrowTable,
	tableToIPC,
	Utf8,
	vectorFromArray,
} from 'apache-arrow';
import { accessGraph } from '../access-page';
import { warehouse } from '../warehouse';
import {
	ALICE,
	AUDIO_TEAM,
	BOB,
	CAPTIONS,
	CAROL,
	CONTRACT,
	DROPPED,
	INGEST,
	NAMESPACES,
	namespaceObject,
	PROJECT,
	TABLES,
	TRANSCRIBE,
	TRANSCRIPTS,
	WAREHOUSE,
	type Table,
	type TableName,
	type Version,
} from './story';

type Answers = Record<string, unknown>;

const enc = encodeURIComponent;
const everyTable = Object.values(TABLES);

const rowsAt = (table: Table, version: number): number =>
	table.versions.slice(0, version).reduce((sum, { added }) => sum + added, 0);

/** Lance's name for what the catalog calls the operation. */
const LANCE: Readonly<Record<Version['operation'], string>> = {
	create_table: 'Overwrite',
	insert: 'Append',
	update: 'Update',
	delete: 'Delete',
	add_columns: 'Merge',
	update_field_metadata: 'UpdateConfig',
};

const runOf = ({ job }: Version, table: Table, version: number) =>
	job === undefined
		? {}
		: {
				job,
				job_namespace: 'pipelines',
				run_id: `0198c3a1-0000-7000-8000-${table.uuid.slice(-4)}0000000${version}`,
			};

const numbered = (table: Table): [version: number, Version][] =>
	table.versions.map((version, i) => [i + 1, version]);

const provenance = (table: Table, version: number, made: Version) => ({
	table: table.id,
	uuid: table.uuid,
	version,
	operation: made.operation,
	author: made.author,
	committed_at: made.at,
	inputs: (made.reads ?? []).map(([name, read]) => ({
		uuid: TABLES[name].uuid,
		name: TABLES[name].id,
		standing: true,
		version: read,
	})),
	complete: true,
	...runOf(made, table, version),
});

/** What a table was written from, or what was written from it, as far as that goes. */
function lineage(from: Table, direction: 'upstream' | 'downstream') {
	const reads = everyTable.flatMap((output) => {
		const newest = numbered(output).findLast(([, { reads: read }]) => read !== undefined);
		if (newest === undefined) return [];
		const [version, made] = newest;
		return (made.reads ?? []).map(([name]) => ({ input: TABLES[name], output, version, made }));
	});
	const [near, far] =
		direction === 'upstream' ? (['output', 'input'] as const) : (['input', 'output'] as const);
	const depths = new Map([[from, 0]]);
	const links = new Set<(typeof reads)[number]>();
	for (const [table, depth] of depths)
		for (const link of reads.filter((read) => read[near] === table)) {
			links.add(link);
			if (!depths.has(link[far])) depths.set(link[far], depth + 1);
		}
	return {
		table: from.id,
		uuid: from.uuid,
		direction,
		depth: 20,
		tables: [...depths]
			.filter(([, depth]) => depth > 0)
			.map(([{ uuid, id }, depth]) => ({
				uuid,
				name: id,
				standing: true,
				depth,
				via_hidden: false,
			})),
		links: [...links].map(({ input, output, version, made }) => ({
			input: input.uuid,
			output: output.uuid,
			first_declared_at: made.at,
			commit: {
				version,
				committed_at: made.at,
				author: made.author,
				job: made.job,
				job_namespace: 'pipelines',
			},
		})),
		complete: true,
	};
}

/** The project's own: it keeps old versions for a week. */
const POLICY = {
	retention_days: 7,
	compact_enabled: true,
	cleanup_enabled: true,
	optimize_indices_enabled: true,
};

function tableAnswers(table: Table): Answers {
	const id = enc(table.id);
	const latest = table.versions.length;
	const rows = rowsAt(table, latest);
	const each = Math.round(rows / table.files);
	const writes = numbered(table).filter(([, made]) => made.operation !== 'update_field_metadata');
	const [lastVersion, last] = writes.at(-1)!;
	return {
		[`POST /v1/table/${id}/describe`]: {
			version: latest,
			location: `s3://acme-media/${table.id.split('$').slice(1).join('/')}`,
			schema: { fields: table.columns },
			metadata: { description: table.description },
		},
		[`POST /v1/table/${id}/stats`]: {
			num_rows: rows,
			total_bytes: table.bytes - table.inFiles,
			num_indices: 0,
			fragment_stats: {
				num_fragments: table.files,
				num_small_fragments: table.files,
				lengths: { min: each, max: each, mean: each, p25: each, p50: each, p75: each, p99: each },
			},
		},
		[`GET /management/v1/table/${id}/size`]: {
			version: latest,
			bytes: table.bytes,
			blob_bytes: table.inFiles,
			complete: true,
		},
		[`POST /v1/table/${id}/tags/list`]: {
			tags: Object.fromEntries(
				Object.entries(table.tags).map(([tag, version]) => [tag, { version, manifestSize: 1024 }]),
			),
		},
		[`POST /v1/table/${id}/branches/list`]: { branches: {} },
		[`POST /management/v1/table/${id}/branches/deleted/list`]: { branches: [], grace_days: 7 },
		[`POST /v1/table/${id}/index/list`]: { indexes: [] },
		[`POST /management/v1/table/${id}/policy/describe`]: {
			kind: 'table',
			id: table.id,
			set: false,
			effective: { kind: 'project', id: PROJECT, ...POLICY },
		},
		[`GET /management/v1/table/${id}/tasks`]: {
			trash: [],
			maintenance: {
				attempted_at: '2026-12-17T03:00:00Z',
				outcome: 'ok',
				summary: 'nothing to remove',
				consecutive_failures: 0,
			},
		},
		[`GET /management/v1/table/${id}/history`]: {
			table: table.id,
			versions: numbered(table)
				.map(([version, made]) => ({
					version,
					timestamp: made.at,
					operation: LANCE[made.operation],
					recorded_operation: made.operation,
					rows: rowsAt(table, version),
					rows_changed: made.added,
					author: made.author,
					...(made.predicate === undefined ? {} : { predicate: made.predicate }),
					...runOf(made, table, version),
				}))
				.toReversed(),
		},
		[`GET /management/v1/table/${id}/provenance`]: provenance(table, lastVersion, last),
		...Object.fromEntries(
			numbered(table).map(([version, made]) => [
				`GET /management/v1/table/${id}/provenance?version=${version}`,
				provenance(table, version, made),
			]),
		),
		[`GET /management/v1/table/${id}/upstream`]: lineage(table, 'upstream'),
		[`GET /management/v1/table/${id}/downstream`]: lineage(table, 'downstream'),
	};
}

/** Every commit of the week, oldest first. */
const COMMITS = everyTable
	.flatMap((table) => numbered(table).map(([version, made]) => ({ table, version, made })))
	.toSorted((a, b) => a.made.at.localeCompare(b.made.at));

const FEED = COMMITS.map(({ table, version, made }, i) => ({
	seq: i + 1,
	event: {
		specversion: '1.0',
		datacontenttype: 'application/json',
		id: `${table.uuid}@${version}`,
		source: 'urn:rask:catalog',
		type: 'rask.lineage.run.complete.v1',
		subject: `table:${table.uuid}`,
		time: made.at,
		data: {
			eventType: 'COMPLETE',
			eventTime: made.at,
			run: {
				facets: {
					rask_lance: { operation: made.operation, version },
					rask_author: { sub: made.author },
				},
			},
			job: { namespace: 'pipelines', name: made.job ?? 'by-hand' },
			outputs: [{ name: table.id, facets: { rask_lance: { tableUuid: table.uuid } } }],
		},
	},
}));

const beneath = (prefix: string): Table[] => everyTable.filter(({ id }) => id.startsWith(prefix));

const RECORD = {
	project: PROJECT,
	warehouses: [{ id: WAREHOUSE, bucket: 'acme-media', status: 'active' }],
	admins: [`user:${ALICE}`],
};

const due = (table: Table, candidates: number) => ({
	table: table.id,
	uuid: table.uuid,
	version: table.versions.length,
	evaluated_at: '2026-12-17T03:00:00Z',
	compaction: { candidate_fragments: candidates, fragments: table.files, tasks: 1 },
	indices: [],
	jobs: [{ operation: 'compact', options: {} }],
});

const estate: Answers = {
	'GET /management/v1/projects': { projects: [RECORD] },
	[`GET /management/v1/projects/${PROJECT}`]: RECORD,
	'GET /management/v1/warehouses': {
		warehouses: [
			warehouse(WAREHOUSE, { bucket: 'acme-media', created_at: '2026-12-14T08:02:00Z' }),
		],
	},
	[`GET /management/v1/warehouses/${WAREHOUSE}`]: warehouse(WAREHOUSE, {
		bucket: 'acme-media',
		created_at: '2026-12-14T08:02:00Z',
	}),
	[`GET /management/v1/warehouses/${WAREHOUSE}/trash`]: { objects: [DROPPED] },
	[`GET /management/v1/warehouses/${WAREHOUSE}/statistics`]: {
		tables: everyTable.length,
		namespaces: NAMESPACES.length,
		children: NAMESPACES.map((name) => ({
			namespace: `${WAREHOUSE}$${name}`,
			tables: beneath(`${WAREHOUSE}$${name}$`).length,
			namespaces: 0,
		})),
	},
	// The listing of the root names every warehouse.
	'GET /v1/namespace/%24/list': { namespaces: [WAREHOUSE] },
	[`GET /v1/namespace/${WAREHOUSE}/list`]: { namespaces: NAMESPACES },
	...Object.fromEntries(
		NAMESPACES.flatMap((name) => {
			const id = enc(`${WAREHOUSE}$${name}`);
			const tables = beneath(`${WAREHOUSE}$${name}$`).map((table) => table.id.split('$').at(-1));
			return [
				[`GET /v1/namespace/${id}/list`, { namespaces: [] }],
				[`GET /v1/namespace/${id}/table/list`, { tables }],
			];
		}),
	),
	'GET /management/v1/tables': {
		tables: everyTable.map(({ id }) => id),
		protected: [TABLES.recordings.id],
	},
	'GET /management/v1/maintenance/due': {
		tables: [due(TABLES.photos, 38), due(TABLES.captions, 31)],
		page_token: null,
	},
	'GET /management/v1/events-owed/refused': { events: [], next: null },
	[`GET /management/v1/projects/${PROJECT}/policies`]: {
		project: PROJECT,
		buckets: ['acme-media'],
		warehouses: [WAREHOUSE],
		policies: [{ kind: 'project', id: PROJECT, set: true, ...POLICY }],
	},
	[`GET /management/v1/projects/${PROJECT}/commits`]: {
		project: PROJECT,
		commits: COMMITS.map(({ table, version, made }) => ({
			table: table.id,
			uuid: table.uuid,
			version,
			operation: made.operation,
			author: made.author,
			committed_at: made.at,
		})).toReversed(),
		complete: true,
		page_token: null,
	},
	'GET /management/v1/commit-events?limit=500': {
		events: FEED,
		cursor: FEED.length,
		reset: false,
	},
	'GET /management/v1/commit-events?limit=1': {
		events: FEED.slice(-1),
		cursor: FEED.length,
		reset: false,
	},
	// Nothing is written while a picture is taken.
	[`GET /management/v1/commit-events?since=${FEED.length}&limit=100`]: {
		events: [],
		cursor: FEED.length,
		reset: false,
	},
};

const RECORDINGS = enc(TABLES.recordings.id);
const AUDIO = enc(`${WAREHOUSE}$audio`);
const ROLE_ROW = {
	id: AUDIO_TEAM,
	project: PROJECT,
	name: 'audio-team',
	created_at: '2026-12-14T10:02:00Z',
	created_by: `user:${ALICE}`,
	managed_by: 'self',
};
/** As the store holds it, with the `:` of a key percent-encoded. */
const subject = (key: string): string => `user:${enc(key)}`;

type Grant = { who: string; relation: string; since: string };
const grantsOn = (object: string, grants: Grant[]) => {
	const { nodes, edges } = accessGraph(
		object,
		grants.map(({ who, relation }) => ({ source: who, target: object, relation })),
	);
	return { object, nodes, edges: edges.map((edge, i) => ({ ...edge, since: grants[i]?.since })) };
};
const list = (users: string[], relations: string[]) =>
	relations.map((relation) => ({ relation, users: users.map(subject) }));

/** Who can reach `recordings`, and through what. */
const access: Answers = {
	[`POST /management/v1/table/${RECORDINGS}/access/list`]: {
		object: `table:${TABLES.recordings.uuid}`,
		name: TABLES.recordings.id,
		grants: [
			...list([ALICE, BOB, CAROL, INGEST, TRANSCRIBE], ['can_get_metadata', 'can_read_data']),
			...list([ALICE, CAROL, INGEST], ['can_write_data']),
			...list(
				[ALICE],
				[
					'can_drop',
					'can_maintain',
					'can_create_tag',
					'can_classify',
					'can_decide_access',
					'can_grant_reader',
				],
			),
		],
	},
	[`POST /management/v1/table/${RECORDINGS}/access/graph`]: grantsOn(
		`table:${TABLES.recordings.uuid}`,
		[
			{ who: subject(BOB), relation: 'reader', since: '2026-12-16T09:05:00Z' },
			{ who: subject(TRANSCRIBE), relation: 'reader', since: '2026-12-14T13:50:00Z' },
		],
	),
	[`POST /management/v1/namespace/${AUDIO}/access/graph`]: grantsOn(namespaceObject('audio'), [
		{ who: `role:${AUDIO_TEAM}#assignee`, relation: 'writer', since: '2026-12-14T10:05:00Z' },
		{ who: subject(INGEST), relation: 'writer', since: '2026-12-14T08:20:00Z' },
	]),
	[`POST /management/v1/warehouse/${WAREHOUSE}/access/graph`]: grantsOn(
		`warehouse:${WAREHOUSE}`,
		[],
	),
	[`POST /management/v1/projects/${PROJECT}/access/graph`]: grantsOn(`project:${PROJECT}`, [
		{ who: subject(ALICE), relation: 'admin', since: '2026-12-14T08:00:00Z' },
	]),
	[`POST /management/v1/namespace/${AUDIO}/managed-access/describe`]: {
		object: namespaceObject('audio'),
		managed_access: false,
	},
	[`POST /management/v1/warehouse/${WAREHOUSE}/managed-access/describe`]: {
		object: `warehouse:${WAREHOUSE}`,
		managed_access: false,
	},
	[`GET /management/v1/namespace/${AUDIO}/access/declared`]: { grants: [] },
	[`GET /management/v1/warehouse/${WAREHOUSE}/access/declared`]: { grants: [] },
	[`GET /management/v1/projects/${PROJECT}/access/declared`]: { grants: [] },
	[`GET /management/v1/projects/${PROJECT}/roles`]: { roles: [ROLE_ROW] },
	[`GET /management/v1/projects/${PROJECT}/roles/${AUDIO_TEAM}`]: {
		...ROLE_ROW,
		assignees: [{ user: subject(CAROL), since: '2026-12-14T10:05:00Z' }],
	},
	[`GET /management/v1/projects/${PROJECT}/members`]: {
		members: [
			{ user: subject(ALICE), relation: 'admin', managed_by: 'self' },
			{ user: subject(BOB), relation: 'member', managed_by: 'self' },
			{ user: subject(CAROL), relation: 'member', managed_by: 'self' },
		],
	},
	[`POST /management/v1/table/${RECORDINGS}/contract/describe`]: {
		table: TABLES.recordings.id,
		uuid: TABLES.recordings.uuid,
		...CONTRACT,
	},
};

export const ANSWERS: Answers = {
	...estate,
	...access,
	...Object.assign({}, ...everyTable.map(tableAnswers)),
};

const PREVIEWED = 50;
const pick = <T>(from: readonly T[], i: number): T => from[i % from.length]!;
const ids = Array.from({ length: PREVIEWED }, (_, i) => i + 1);
const int64 = (values: number[]) => vectorFromArray(values.map(BigInt), new Int64());
const utf8 = (values: string[]) => vectorFromArray(values, new Utf8());

/** The first rows of a table, as the Arrow file that the catalog answers a query with. */
export const ROWS: Readonly<Partial<Record<TableName, Buffer>>> = {
	captions: Buffer.from(
		tableToIPC(
			new ArrowTable({
				id: int64(ids),
				photo_id: int64(ids.map((id) => 1000 + id)),
				caption: utf8(ids.map((_, i) => pick(CAPTIONS, i)[0])),
				place: utf8(ids.map((_, i) => pick(CAPTIONS, i)[1])),
				confidence: vectorFromArray(
					ids.map((_, i) => 0.99 - ((i * 7) % 23) / 100),
					new Float32(),
				),
			}),
			'file',
		),
	),
	transcripts: Buffer.from(
		tableToIPC(
			new ArrowTable({
				id: int64(ids),
				recording_id: int64(ids),
				text: utf8(ids.map((_, i) => pick(TRANSCRIPTS, i)[0])),
				language: utf8(ids.map((_, i) => pick(TRANSCRIPTS, i)[1])),
			}),
			'file',
		),
	),
};
