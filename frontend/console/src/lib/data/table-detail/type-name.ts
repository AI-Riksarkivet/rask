export interface SchemaField {
	name: string;
	type?: unknown;
	nullable?: boolean;
	metadata?: Record<string, string>;
}

/** The name of a field's Arrow type, which the catalog sends as `{type: …}`. */
export function typeName(t: unknown): string {
	if (t && typeof t === 'object' && 'type' in t) return String((t as { type: unknown }).type);
	return String(t ?? '—');
}
