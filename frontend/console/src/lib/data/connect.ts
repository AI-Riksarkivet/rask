/**
 * Python snippets that open a table, a namespace or a warehouse through the catalog's Lance REST namespace
 * (`lance_docs/ns_catalog/namespace/supported-catalogs/lance-rest.md`). A snippet never holds a secret: the
 * bearer is read from the environment.
 */
import { DELIMITER } from '#lib/api/identifiers.ts';
import { catalogPath } from '#lib/catalog-trail.ts';

/** What the console signed in with; `null` where sign-in is off. */
export type SignIn = { issuer: string; scopes: readonly string[] } | null;

export type ConnectRequest = {
	/** The catalog's public base, the namespace client's `uri`. */
	catalogUrl: string;
	id: string;
	kind: 'table' | 'namespace' | 'warehouse';
	signIn: SignIn;
};

/** Dex's scope that puts an audience in the token's `aud`. */
const AUDIENCE_SCOPE = 'audience:server:client_id:';

/** A list of strings as a Python list literal. */
function pyList(items: readonly string[]): string {
	return `[${items.map((item) => JSON.stringify(item)).join(', ')}]`;
}

const READS = {
	table: 'Reads the table',
	namespace: 'Lists the tables of the namespace',
	warehouse: 'Lists the namespaces of the warehouse',
} as const satisfies Record<ConnectRequest['kind'], string>;

/** The comment above a snippet. */
function header({ id, kind, signIn }: ConnectRequest): string {
	const lines = [
		`# ${READS[kind]} ${catalogPath(id)} through the lakehouse's catalog, a Lance REST namespace.`,
	];
	if (signIn === null) {
		lines.push('# This lakehouse signs nobody in, so no bearer is sent.');
	} else {
		const scope = signIn.scopes.find((s) => s.startsWith(AUDIENCE_SCOPE));
		lines.push(
			scope
				? `# RASK_TOKEN is a bearer from ${signIn.issuer} for the audience ${scope.slice(AUDIENCE_SCOPE.length)}\n# (scope "${scope}").`
				: `# RASK_TOKEN is a bearer from ${signIn.issuer} that the lakehouse accepts.`,
		);
	}
	if (kind === 'table') {
		lines.push(
			'# The catalog vends a short-lived storage credential for the table on each open:',
			'# no storage key is written here.',
		);
	}
	return lines.join('\n');
}

/** The namespace client's properties, as a Python dict literal. */
function properties({ catalogUrl, signIn }: ConnectRequest): string {
	const auth =
		signIn === null
			? ''
			: `\n        "headers.Authorization": f"Bearer {os.environ['RASK_TOKEN']}",`;
	return `{\n        "uri": ${JSON.stringify(catalogUrl)},${auth}\n    }`;
}

export function connectSnippets(request: ConnectRequest): { pylance: string; lancedb: string } {
	const segments = request.id.split(DELIMITER);
	const head = header(request);
	const imports = request.signIn === null ? '' : 'import os\n\n';
	const props = properties(request);
	const name = segments.at(-1) ?? '';
	const parent = pyList(segments.slice(0, -1));

	const id = pyList(segments);
	const pylanceUse = {
		table: `table = lance.dataset(namespace_client=catalog, table_id=${id})\nprint(table.count_rows())\n`,
		namespace: `print(catalog.list_tables(ListTablesRequest(id=${id})).tables)\n`,
		warehouse: `print(catalog.list_namespaces(ListNamespacesRequest(id=${id})).namespaces)\n`,
	}[request.kind];
	const pylanceImports = {
		table: 'import lance\nimport lance_namespace\n',
		namespace: 'import lance_namespace\nfrom lance_namespace import ListTablesRequest\n',
		warehouse: 'import lance_namespace\nfrom lance_namespace import ListNamespacesRequest\n',
	}[request.kind];
	const pylance = `${head}\n${imports}${pylanceImports}\ncatalog = lance_namespace.connect(\n    "rest",\n    ${props},\n)\n${pylanceUse}`;

	const lancedbUse = {
		table: `table = db.open_table(${JSON.stringify(name)}, namespace_path=${parent})\nprint(table.count_rows())\n`,
		namespace: `print(db.list_tables(namespace_path=${id}).tables)\n`,
		warehouse: `print(db.list_namespaces(namespace_path=${id}).namespaces)\n`,
	}[request.kind];
	const lancedb = `${head}\n${imports}import lancedb\n\ndb = lancedb.connect_namespace(\n    "rest",\n    ${props},\n)\n${lancedbUse}`;

	return { pylance, lancedb };
}
