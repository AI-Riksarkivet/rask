/**
 * Labels: names a project defines, attached to its tables and namespaces. A label authorizes nothing. An object
 * in the estate's own warehouse belongs to no project, and its label doors answer 400.
 */
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';

type DefinitionWire = components['schemas']['LabelDefinition'];
type DefineWire = components['schemas']['LabelDefinitionRequest'];
type ObjectLabelsWire = components['schemas']['ObjectLabelsResponse'];
type LabelledWire = components['schemas']['LabelledObjectsResponse'];

/** The kinds of object a label can be attached to. */
export const LABEL_SCOPES = ['namespace', 'table'] as const;
export type LabelScope = (typeof LABEL_SCOPES)[number];

/** What a label carries: nothing (a marker), a text of its own, or one of the allowed values. */
export const LABEL_KINDS = ['marker', 'free_text', 'enumerated'] as const;
export type LabelKind = (typeof LABEL_KINDS)[number];

export const KIND_NAMES: Record<LabelKind, string> = {
	marker: 'marker',
	free_text: 'free text',
	enumerated: 'one of a list',
};

export const LabelDefinitionSchema = mirrors<DefinitionWire>()(
	v.object({
		uuid: v.string(),
		project: v.string(),
		name: v.string(),
		description: v.optional(v.nullable(v.string())),
		scope: v.array(v.picklist(LABEL_SCOPES)),
		kind: v.picklist(LABEL_KINDS),
		allowed_values: v.optional(v.nullable(v.array(v.string()))),
		defined_by: v.optional(v.nullable(v.string())),
		defined_at: v.string(),
	}),
);
export type LabelDefinition = v.InferOutput<typeof LabelDefinitionSchema>;

/** Defines a new label, or changes the definition that holds the name. */
export const DefineLabelSchema = mirrors<DefineWire>()(
	v.object({
		name: v.string(),
		description: v.optional(v.nullable(v.string())),
		scope: v.array(v.picklist(LABEL_SCOPES)),
		kind: v.picklist(LABEL_KINDS),
		allowed_values: v.optional(v.nullable(v.array(v.string()))),
		/** The present name of the label to rename to `name`; the objects that carry it keep it. */
		renamed_from: v.optional(v.nullable(v.string())),
	}),
);
export type DefineLabel = v.InferOutput<typeof DefineLabelSchema>;

/** Who set a label on an object, and when. */
const LabelAttachmentSchema = mirrors<components['schemas']['LabelAttachment']>()(
	v.object({ set_at: v.string(), set_by: v.optional(v.nullable(v.string())) }),
);
export type LabelAttachment = v.InferOutput<typeof LabelAttachmentSchema>;

/** An object's labels, each with its value (`null` for a marker). A describe also answers `available`, the
 *  definitions that may be attached to it. */
export const ObjectLabelsSchema = mirrors<ObjectLabelsWire>()(
	v.object({
		kind: v.picklist(LABEL_SCOPES),
		id: v.string(),
		uuid: v.string(),
		labels: v.record(v.string(), v.nullable(v.string())),
		attachments: v.record(v.string(), LabelAttachmentSchema),
		available: v.optional(v.nullable(v.array(LabelDefinitionSchema))),
	}),
);
export type ObjectLabels = v.InferOutput<typeof ObjectLabelsSchema>;
export type Labels = ObjectLabels['labels'];
/** By label name, as `Labels` is. */
export type Attachments = ObjectLabels['attachments'];

/** A project's labelled objects, those the caller may see. */
export const LabelledObjectsSchema = mirrors<LabelledWire>()(
	v.object({
		project: v.string(),
		objects: v.array(ObjectLabelsSchema),
		page_token: v.optional(v.nullable(v.string())),
	}),
);
export type LabelledObjects = v.InferOutput<typeof LabelledObjectsSchema>;

export function labelChip(name: string, value: string | null): string {
	return value === null ? name : `${name}=${value}`;
}

export function labelChips(labels: Labels): string[] {
	return Object.keys(labels)
		.sort()
		.map((name) => labelChip(name, labels[name] ?? null));
}

/** The definitions a `kind` of object may carry, sorted by name. */
export function definitionsFor(
	definitions: readonly LabelDefinition[],
	kind: LabelScope,
): LabelDefinition[] {
	return definitions
		.filter((d) => d.scope.includes(kind))
		.sort((a, b) => a.name.localeCompare(b.name));
}

/** Holds the kind, because a table and a namespace may have the same id. */
export function objectKey(kind: LabelScope, id: string): string {
	return `${kind}:${id}`;
}

/** The URL parameter a catalog list keeps its label filter in. */
export const LABEL_PARAM = 'label';

/** The label the URL filters by, or `''` for any label. */
export function labelFilterOf(url: {
	readonly searchParams: { get(name: string): string | null };
}): string {
	return url.searchParams.get(LABEL_PARAM) ?? '';
}

export type LabelOption = { value: string; label: string; disabled?: boolean };

/** The label filter's choices: any label, then each of `names`. A `current` that is not among them is shown as a
 *  choice that cannot be picked. */
export function labelOptions(names: readonly string[], current: string): LabelOption[] {
	const sorted = [...new Set(names)].sort();
	const options: LabelOption[] = [
		{ value: '', label: 'any label' },
		...sorted.map((n) => ({ value: n, label: n })),
	];
	if (current && !sorted.includes(current))
		options.push({ value: current, label: `${current} (on nothing you can see)`, disabled: true });
	return options;
}
