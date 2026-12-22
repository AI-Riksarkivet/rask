/**
 * A table's data contract: the ODCS v3 document its owner set, whose columns every commit must keep. The
 * console only shows it.
 */
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';

type ContractWire = components['schemas']['ContractResponse'];

/** One ODCS property: a column, or a field nested in one. */
export type ContractProperty = {
	name: string;
	physicalType?: string | undefined;
	required?: boolean | undefined;
	primaryKey?: boolean | undefined;
	properties?: ContractProperty[] | undefined;
};

const PropertySchema: v.GenericSchema<ContractProperty> = v.object({
	name: v.string(),
	physicalType: v.optional(v.string()),
	required: v.optional(v.boolean()),
	primaryKey: v.optional(v.boolean()),
	properties: v.optional(v.array(v.lazy(() => PropertySchema))),
});

const SchemaObjectSchema = v.object({
	name: v.string(),
	properties: v.optional(v.array(PropertySchema)),
});

export const ContractDocumentSchema = v.object({
	apiVersion: v.string(),
	kind: v.string(),
	id: v.string(),
	version: v.string(),
	status: v.string(),
	name: v.optional(v.string()),
	schema: v.optional(v.array(SchemaObjectSchema)),
});
export type ContractDocument = v.InferOutput<typeof ContractDocumentSchema>;

export const ContractResponseSchema = mirrors<ContractWire, 'contract'>()(
	v.object({
		table: v.string(),
		uuid: v.string(),
		// The generated type leaves the document open, so this names the fields the console shows.
		contract: v.optional(v.nullable(ContractDocumentSchema)),
		set_by: v.optional(v.nullable(v.string())),
		set_at: v.optional(v.nullable(v.string())),
	}),
);
export type ContractResponse = v.InferOutput<typeof ContractResponseSchema>;

/** One column the contract names; a nested field has a dotted path (`address.city`). */
export type ContractColumn = {
	path: string;
	physicalType: string | null;
	required: boolean;
	primaryKey: boolean;
};

/** Every column of the document, each nested one after its parent. */
export function contractColumns(document: ContractDocument): ContractColumn[] {
	const out: ContractColumn[] = [];
	const walk = (properties: readonly ContractProperty[], prefix: string): void => {
		for (const property of properties) {
			const path = prefix ? `${prefix}.${property.name}` : property.name;
			out.push({
				path,
				physicalType: property.physicalType ?? null,
				required: property.required === true,
				primaryKey: property.primaryKey === true,
			});
			if (property.properties) walk(property.properties, path);
		}
	};
	for (const object of document.schema ?? []) walk(object.properties ?? [], '');
	return out;
}
