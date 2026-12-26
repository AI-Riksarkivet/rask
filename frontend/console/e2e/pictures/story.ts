// What the pictures of the documentation show: one small estate in one week of December 2026. Every picture tells the
// same story, so a number that stands on two pages is written here once.

/** When every picture is taken. */
export const NOW = new Date('2026-12-17T18:05:00Z');

export const PROJECT = 'acme';
export const WAREHOUSE = 'media';

const account = (name: string): string => `kubernetes~system:serviceaccount:acme:${name}`;
export const ALICE = 'dex~alice';
export const BOB = 'dex~bob';
export const CAROL = 'dex~carol';
export const INGEST = account('ingest');
export const TRANSCRIBE = account('transcribe');
const EMBED_TEXTS = account('embed-texts');

export const PEOPLE = { [ALICE]: 'Alice', [BOB]: 'Bob', [CAROL]: 'Carol' };

/** The role that Carol is in. */
export const AUDIO_TEAM = '6f1c2b8e-1d2a-4c3b-9e8f-0a1b2c3d4e5f';

/** A time on a day of the week, Monday the 14th to Thursday the 17th. */
const at = (day: 14 | 15 | 16 | 17, time: string): string => `2026-12-${day}T${time}:00Z`;

type Operation =
	| 'create_table'
	| 'insert'
	| 'update'
	| 'delete'
	| 'add_columns'
	| 'update_field_metadata';

export type Version = {
	at: string;
	operation: Operation;
	/** How many rows it added; negative for those it removed. */
	added: number;
	author: string;
	job?: string;
	/** The tables that the job read, each with its version. */
	reads?: readonly [table: TableName, version: number][];
	predicate?: string;
};

type Column = {
	name: string;
	type: { type: string; length?: number; fields?: Column[] };
	nullable: boolean;
	metadata?: Record<string, string>;
};

export type Table = {
	id: string;
	uuid: string;
	description: string;
	columns: Column[];
	/** The first is version 1. */
	versions: readonly Version[];
	bytes: number;
	/** How much of `bytes` lies in blob files. */
	inFiles: number;
	files: number;
	tags: Record<string, number>;
	labels: Record<string, string | null>;
};

const column = (name: string, type: string, more: Partial<Column> = {}): Column => ({
	name,
	type: { type },
	nullable: false,
	...more,
});
const file = (name: string, description: string): Column =>
	column(name, 'large_binary', {
		metadata: { 'ARROW:extension:name': 'lance.blob.v2', description },
	});

export type TableName = 'photos' | 'captions' | 'recordings' | 'transcripts' | 'embeddings';

export const TABLES: Readonly<Record<TableName, Table>> = {
	photos: {
		id: 'media$images$photos',
		uuid: '2f6b8c10-7a41-4e0d-9b52-0c5d1e7f3a01',
		description: 'Photographs, one picture a row.',
		columns: [
			column('id', 'int64'),
			file('picture', 'The picture as it was taken'),
			column('width', 'int32'),
			column('height', 'int32'),
			column('taken_at', 'timestamp:us:UTC', { nullable: true }),
			column('place', 'utf8', { nullable: true }),
		],
		versions: [
			{
				at: at(14, '08:12'),
				operation: 'create_table',
				added: 12_400,
				author: INGEST,
				job: 'ingest',
			},
			{ at: at(15, '06:00'), operation: 'insert', added: 9_800, author: INGEST, job: 'ingest' },
			{ at: at(16, '06:05'), operation: 'insert', added: 10_640, author: INGEST, job: 'ingest' },
			{ at: at(16, '15:20'), operation: 'update', added: 0, author: BOB },
		],
		bytes: 126_900_000_000,
		inFiles: 126_880_000_000,
		files: 46,
		tags: {},
		labels: { stage: 'raw' },
	},
	captions: {
		id: 'media$images$captions',
		uuid: '2f6b8c10-7a41-4e0d-9b52-0c5d1e7f3a02',
		description: 'What each photo shows, in one sentence.',
		columns: [
			column('id', 'int64'),
			column('photo_id', 'int64'),
			column('caption', 'utf8'),
			column('place', 'utf8', { nullable: true }),
			column('confidence', 'float32'),
		],
		versions: [
			{
				at: at(14, '12:30'),
				operation: 'create_table',
				added: 12_400,
				author: BOB,
				job: 'caption-photos',
				reads: [['photos', 1]],
			},
			{
				at: at(15, '09:15'),
				operation: 'insert',
				added: 9_800,
				author: BOB,
				job: 'caption-photos',
				reads: [['photos', 2]],
			},
			{
				at: at(16, '09:40'),
				operation: 'insert',
				added: 10_640,
				author: BOB,
				job: 'caption-photos',
				reads: [['photos', 3]],
			},
		],
		bytes: 4_180_000,
		inFiles: 0,
		files: 31,
		tags: {},
		labels: { stage: 'checked' },
	},
	recordings: {
		id: 'media$audio$recordings',
		uuid: '2f6b8c10-7a41-4e0d-9b52-0c5d1e7f3a03',
		description:
			'Short interviews from the harbour, the streets and the market, one sound file a row.',
		columns: [
			column('id', 'int64'),
			file('sound', 'The recording as it was made'),
			column('seconds', 'float64'),
			column('sample_rate', 'int32'),
			column('speaker', 'utf8', { nullable: true, metadata: { 'rask.classification': 'pii' } }),
		],
		versions: [
			{ at: at(14, '08:30'), operation: 'create_table', added: 420, author: INGEST, job: 'ingest' },
			{ at: at(14, '09:40'), operation: 'update_field_metadata', added: 0, author: ALICE },
			{ at: at(15, '06:10'), operation: 'insert', added: 400, author: INGEST, job: 'ingest' },
			{ at: at(17, '06:10'), operation: 'insert', added: 440, author: INGEST, job: 'ingest' },
		],
		bytes: 9_240_000_000,
		inFiles: 9_239_900_000,
		files: 3,
		tags: {},
		labels: { stage: 'raw', 'personal-data': null },
	},
	transcripts: {
		id: 'media$audio$transcripts',
		uuid: '2f6b8c10-7a41-4e0d-9b52-0c5d1e7f3a04',
		description: 'What is said in each recording.',
		columns: [
			column('id', 'int64'),
			column('recording_id', 'int64'),
			column('text', 'utf8'),
			column('language', 'utf8', { nullable: true }),
		],
		versions: [
			{
				at: at(14, '14:05'),
				operation: 'create_table',
				added: 420,
				author: TRANSCRIBE,
				job: 'transcribe',
				reads: [['recordings', 2]],
			},
			{
				at: at(15, '07:02'),
				operation: 'insert',
				added: 400,
				author: TRANSCRIBE,
				job: 'transcribe',
				reads: [['recordings', 3]],
			},
			{
				at: at(15, '10:26'),
				operation: 'delete',
				added: -3,
				author: CAROL,
				predicate: "text = ''",
			},
			{ at: at(16, '11:15'), operation: 'add_columns', added: 0, author: CAROL },
			{
				at: at(17, '07:03'),
				operation: 'insert',
				added: 440,
				author: TRANSCRIBE,
				job: 'transcribe',
				reads: [['recordings', 4]],
			},
		],
		bytes: 1_310_000,
		inFiles: 0,
		files: 3,
		tags: { reviewed: 4 },
		labels: { stage: 'checked' },
	},
	embeddings: {
		id: 'media$text$embeddings',
		uuid: '2f6b8c10-7a41-4e0d-9b52-0c5d1e7f3a05',
		description: 'A vector of 768 numbers for each caption and each transcript.',
		columns: [
			column('id', 'int64'),
			column('text', 'utf8'),
			{
				name: 'vector',
				type: { type: 'fixed_size_list', length: 768, fields: [column('item', 'float32')] },
				nullable: false,
			},
		],
		versions: [
			{
				at: at(15, '16:00'),
				operation: 'create_table',
				added: 23_017,
				author: EMBED_TEXTS,
				job: 'embed-texts',
				reads: [
					['captions', 2],
					['transcripts', 3],
				],
			},
			{
				at: at(17, '17:30'),
				operation: 'insert',
				added: 11_080,
				author: EMBED_TEXTS,
				job: 'embed-texts',
				reads: [
					['captions', 3],
					['transcripts', 5],
				],
			},
		],
		bytes: 108_300_000,
		inFiles: 0,
		files: 2,
		tags: {},
		labels: { stage: 'ready' },
	},
};

export const LABELS = [
	{
		name: 'stage',
		kind: 'enumerated',
		scope: ['namespace', 'table'],
		allowed_values: ['raw', 'checked', 'ready'],
		description: 'How far the data has come',
	},
	{
		name: 'personal-data',
		kind: 'marker',
		scope: ['table'],
		description: 'Says something about a person',
	},
	{ name: 'licence', kind: 'free_text', scope: ['table'], description: 'What it may be used for' },
];
export const LABELLED = { set_at: at(14, '10:20'), set_by: `user:${ALICE}` };

/** A table that Bob dropped, which can still be restored. */
export const DROPPED = {
	kind: 'table',
	id: 'media$images$drafts',
	uuid: '2f6b8c10-7a41-4e0d-9b52-0c5d1e7f3a06',
	location: 's3://acme-media/images/drafts',
	dropped_by: BOB,
	dropped_at: at(15, '10:12'),
	expires_at: '2026-12-22T10:12:00Z',
};

export const CONTRACT = {
	set_by: ALICE,
	set_at: at(16, '13:10'),
	contract: {
		apiVersion: 'v3.0.2',
		kind: 'DataContract',
		id: 'recordings',
		version: '1.0.0',
		status: 'active',
		schema: [
			{
				name: 'recordings',
				properties: [
					{ name: 'id', physicalType: 'int64', required: true, primaryKey: true },
					{ name: 'sound', physicalType: 'blob', required: true },
					{ name: 'seconds', physicalType: 'float64', required: true },
				],
			},
		],
	},
};

type Event = {
	action: string;
	object_type: string;
	object_id: string;
	object_name?: string;
	actor: string;
	extra?: Record<string, unknown>;
	occurred_at: string;
};

const NAMESPACE_UUIDS = {
	images: '7a6b5c4d-3e2f-4a1b-9c0d-8e7f6a5b4c01',
	audio: '7a6b5c4d-3e2f-4a1b-9c0d-8e7f6a5b4c02',
	text: '7a6b5c4d-3e2f-4a1b-9c0d-8e7f6a5b4c03',
};
export type NamespaceName = keyof typeof NAMESPACE_UUIDS;
export const NAMESPACES = Object.keys(NAMESPACE_UUIDS) as NamespaceName[];
export const namespaceObject = (name: NamespaceName): string =>
	`namespace:${NAMESPACE_UUIDS[name]}`;

const onTable = (name: TableName) => ({
	object_type: 'table',
	object_id: `table:${TABLES[name].uuid}`,
	object_name: TABLES[name].id,
});

/** The governance events, oldest first. */
export const EVENTS: readonly Event[] = [
	{
		action: 'warehouse_created',
		object_type: 'warehouse',
		object_id: `warehouse:${WAREHOUSE}`,
		actor: `user:${ALICE}`,
		extra: { project: PROJECT },
		occurred_at: at(14, '08:02'),
	},
	...NAMESPACES.map((name, i) => ({
		action: 'namespace_created',
		object_type: 'namespace',
		object_id: namespaceObject(name),
		object_name: `${WAREHOUSE}$${name}`,
		actor: `user:${ALICE}`,
		occurred_at: at(14, `08:0${4 + i}`),
	})),
	{
		action: 'role_created',
		object_type: 'role',
		object_id: `role:${AUDIO_TEAM}`,
		actor: `user:${ALICE}`,
		extra: { project: PROJECT, name: 'audio-team' },
		occurred_at: at(14, '10:02'),
	},
	{
		action: 'label_defined',
		object_type: 'label',
		object_id: 'label:2f6b8c10-7a41-4e0d-9b52-0c5d1e7f3b01',
		actor: `user:${ALICE}`,
		extra: { project: PROJECT, name: 'stage' },
		occurred_at: at(14, '10:15'),
	},
	{
		action: 'table_dropped',
		object_type: 'table',
		object_id: `table:${DROPPED.uuid}`,
		object_name: DROPPED.id,
		actor: `user:${BOB}`,
		occurred_at: DROPPED.dropped_at,
	},
	{
		action: 'grant_added',
		...onTable('recordings'),
		object_type: 'grant',
		actor: `user:${ALICE}`,
		extra: { relation: 'reader', subject: `user:${BOB}` },
		occurred_at: at(16, '09:05'),
	},
	{
		action: 'table_contract_set',
		...onTable('recordings'),
		actor: `user:${ALICE}`,
		occurred_at: CONTRACT.set_at,
	},
	{
		action: 'table_tag_created',
		...onTable('transcripts'),
		actor: `user:${CAROL}`,
		extra: { tag: 'reviewed', version: 4 },
		occurred_at: at(16, '14:40'),
	},
	{
		action: 'table_protected',
		...onTable('recordings'),
		actor: `user:${ALICE}`,
		occurred_at: at(17, '09:12'),
	},
	{
		action: 'table_labelled',
		...onTable('embeddings'),
		actor: `user:${BOB}`,
		extra: { label: 'stage', value: 'ready' },
		occurred_at: at(17, '17:45'),
	},
];

export const CAPTIONS: readonly [caption: string, place: string][] = [
	['Fishing boats tied up along the quay in the early light', 'Harbour'],
	['A woman weighs apples at a market stall', 'Market square'],
	['Two cyclists wait for the tram to pass', 'Mill Street'],
	['Crates of herring stacked beside a blue shed', 'Harbour'],
	['Snow on the awnings before the market opens', 'Market square'],
	['A baker carries a tray of loaves across the street', 'Mill Street'],
	['The ferry leaves the pier with its lights on', 'Harbour'],
	['Children look at a shop window full of paper stars', 'Station Road'],
	['A man mends a net on an upturned box', 'Harbour'],
	['Rain on the cobbles outside the old station', 'Station Road'],
];

/** Short, so that a narrow panel of the workbench has room for the whole table. */
export const TRANSCRIPTS: readonly [text: string, language: string][] = [
	['We go out at four.', 'en'],
	['It was a bigger market then.', 'en'],
	['Brödet är slut före nio.', 'sv'],
	['I hear the ferry from here.', 'en'],
	['The tram stopped outside.', 'en'],
	['Three boats are left.', 'en'],
	['Äpplena är från gården.', 'sv'],
	['My father painted that shed.', 'en'],
	['Nobody buys stars in June.', 'en'],
	['First the net, then coffee.', 'en'],
];
