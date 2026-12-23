import { command, query } from '#lib/reads.svelte.ts';
import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import { catalogPath } from '#lib/catalog-trail.ts';
import { catalogJSON, catalogListing, parsed } from '#lib/doors.ts';
import {
	DefineLabelSchema,
	LABEL_SCOPES,
	LabelDefinitionSchema,
	LabelledObjectsSchema,
	ObjectLabelsSchema,
	type LabelDefinition,
	type LabelledObjects,
	type ObjectLabels,
} from '../labels';

// Labels. A project's members and the estate admin read its definitions and labelled objects; anyone else gets a
// 404. The project's admin defines and deletes a label. Attaching and removing one needs `can_label` on the object.

const enc = encodeURIComponent;

const ObjectRef = { kind: v.picklist(LABEL_SCOPES), id: v.string() };

export const fetchLabelDefinitions = query(
	v.string(),
	async (project): Promise<ApiResult<LabelDefinition[]>> =>
		parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}/labels`),
			v.array(LabelDefinitionSchema),
		),
);

/** Every object of `project` that carries a label and that the caller may see. */
export const fetchLabelledObjects = query(
	v.string(),
	async (project): Promise<ApiResult<LabelledObjects>> =>
		parsed(
			await catalogListing(`/management/v1/projects/${enc(project)}/labels/objects`, 'objects'),
			LabelledObjectsSchema,
		),
);

/** Defines a label, or changes the one with that name; with `renamed_from`, renames that one. Its scope and allowed
 *  values can only grow, and its kind cannot change. */
export const defineLabel = command(
	({ project, label }) =>
		label.renamed_from
			? `Rename label ${label.renamed_from} to ${label.name} in project ${project}`
			: `Define label ${label.name} in project ${project}`,
	v.object({ project: v.string(), label: DefineLabelSchema }),
	async ({ project, label }): Promise<ApiResult<LabelDefinition>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}/labels/define`, {
				method: 'POST',
				body: JSON.stringify(label),
			}),
			LabelDefinitionSchema,
		);
		fetchLabelDefinitions.refreshIfRead(project);
		if (label.renamed_from) {
			fetchLabelledObjects.refreshIfRead(project);
			fetchObjectLabels.refreshEveryRead();
		}
		return result;
	},
);

/** The catalog answers 409 while any object carries the label. */
export const deleteLabel = command(
	({ project, name }) => `Delete label ${name} in project ${project}`,
	v.object({ project: v.string(), name: v.string() }),
	async ({ project, name }): Promise<ApiResult<LabelDefinition>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}/labels/${enc(name)}/delete`, {
				method: 'POST',
			}),
			LabelDefinitionSchema,
		);
		fetchLabelDefinitions.refreshIfRead(project);
		return result;
	},
);

/** The labels one table or namespace carries, and the definitions that may be attached to it. */
export const fetchObjectLabels = query(
	v.object(ObjectRef),
	async ({ kind, id }): Promise<ApiResult<ObjectLabels>> =>
		parsed(
			await catalogJSON(`/management/v1/${kind}/${enc(id)}/labels/describe`, {
				method: 'POST',
				body: '{}',
			}),
			ObjectLabelsSchema,
		),
);

function refreshAfterLabelWrite(
	kind: ObjectLabels['kind'],
	id: string,
	project: string | undefined,
): void {
	fetchObjectLabels.refreshIfRead({ kind, id });
	if (project !== undefined) fetchLabelledObjects.refreshIfRead(project);
}

/** Attaches a label, or changes its value; a marker takes none. Give the object's `project`, or the lists that
 *  show its labels are not read again. */
export const setObjectLabel = command(
	({ kind, id, name }) => `Label ${kind} ${catalogPath(id)} with ${name}`,
	v.object({
		...ObjectRef,
		project: v.optional(v.string()),
		name: v.string(),
		value: v.optional(v.string()),
	}),
	async ({ kind, id, project, name, value }): Promise<ApiResult<ObjectLabels>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/${kind}/${enc(id)}/labels/set`, {
				method: 'POST',
				body: JSON.stringify(value === undefined ? { name } : { name, value }),
			}),
			ObjectLabelsSchema,
		);
		refreshAfterLabelWrite(kind, id, project);
		return result;
	},
);

/** Succeeds where the object does not carry the label too. */
export const removeObjectLabel = command(
	({ kind, id, name }) => `Remove label ${name} from ${kind} ${catalogPath(id)}`,
	v.object({ ...ObjectRef, project: v.optional(v.string()), name: v.string() }),
	async ({ kind, id, project, name }): Promise<ApiResult<ObjectLabels>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/${kind}/${enc(id)}/labels/remove`, {
				method: 'POST',
				body: JSON.stringify({ name }),
			}),
			ObjectLabelsSchema,
		);
		refreshAfterLabelWrite(kind, id, project);
		return result;
	},
);
