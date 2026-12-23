export interface SchemaField {
	name: string;
	type?: unknown;
	nullable?: boolean;
	metadata?: Record<string, string>;
}

/** Whether a column holds files: a binary column, or one of Lance's blob columns, whose Arrow type is a struct. */
export function holdsFiles(field: SchemaField): boolean {
	return (
		/binary|blob/i.test(typeName(field.type)) ||
		field.metadata?.['ARROW:extension:name'] === 'lance.blob.v2'
	);
}

/** The name of a field's Arrow type, which the catalog sends as `{type: …}`. */
export function typeName(t: unknown): string {
	if (t && typeof t === 'object' && 'type' in t) return String((t as { type: unknown }).type);
	return String(t ?? '—');
}
