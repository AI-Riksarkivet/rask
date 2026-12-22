// The response schemas of the access doors, which every kind of object shares, and the maintenance policy's body.
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';

export type AccessList = components['schemas']['AccessListResponse'];
export type AccessCheck = components['schemas']['AccessCheckResponse'];
export type AccessGrant = components['schemas']['AccessGrantResponse'];
export type AccessGraph = components['schemas']['AccessGraphResponse'];
export type MyPermissions = components['schemas']['MyPermissionsResponse'];
export type ManagedAccess = components['schemas']['ManagedAccessResponse'];
/** The kinds of object with access doors. */
export type GrantKind = 'table' | 'namespace' | 'warehouse' | 'project';

/** The kind in an access door's path. Only `projects` is plural, and the wrong form answers 404, which the page
 * would show as having no permission. */
export const ACCESS_SEGMENT: Record<GrantKind, string> = {
	table: 'table',
	namespace: 'namespace',
	warehouse: 'warehouse',
	project: 'projects',
};

/** Every relation the model defines on the type, with who holds it, inherited holders included. */
export const AccessListSchema = mirrors<components['schemas']['AccessListResponse']>()(
	v.object({
		object: v.string(),
		// True when any relation's list was cut at OpenFGA's limit; the page must say the list is partial.
		truncated: v.optional(v.boolean(), false),
		grants: v.array(
			v.object({
				relation: v.string(),
				users: v.array(v.string()),
				truncated: v.optional(v.boolean(), false),
			}),
		),
	}),
);
/** One check's verdict. `user` is the subject as the store holds it (`user:<id>`). */
export const AccessCheckSchema = mirrors<components['schemas']['AccessCheckResponse']>()(
	v.object({
		allowed: v.boolean(),
		object: v.string(),
		relation: v.string(),
		user: v.string(),
	}),
);
/** The caller's own verdict for every `can_*` the model defines on the object. */
export const MyPermissionsSchema = mirrors<components['schemas']['MyPermissionsResponse']>()(
	v.object({
		object: v.string(),
		subject: v.string(),
		permissions: v.record(v.string(), v.boolean()),
	}),
);
/** Whether `managed_access` takes the right to grant away from the owners in this container. */
export const ManagedAccessSchema = mirrors<components['schemas']['ManagedAccessResponse']>()(
	v.object({
		object: v.string(),
		managed_access: v.boolean(),
	}),
);
/** A grant's or a revoke's answer; `granted` says which. */
export const AccessGrantSchema = mirrors<components['schemas']['AccessGrantResponse']>()(
	v.object({
		changed: v.boolean(),
		granted: v.boolean(),
		object: v.string(),
		relation: v.string(),
		user: v.string(),
	}),
);
/** One hop of the authorization graph: the tuples stored on the object, inherited access left out. */
export const AccessGraphSchema = mirrors<components['schemas']['AccessGraphResponse']>()(
	v.object({
		object: v.string(),
		nodes: v.array(v.object({ id: v.string(), label: v.string(), type: v.string() })),
		edges: v.array(
			v.object({
				relation: v.string(),
				source: v.string(),
				target: v.string(),
				/** When a time-limited grant ends, or ended. */
				expires_at: v.optional(v.nullable(v.string())),
				/** When the grant was made. */
				since: v.optional(v.nullable(v.string())),
			}),
		),
	}),
);
/** The grants made on a warehouse or a namespace and on everything in it. */
export const ScopedGrantPageSchema = mirrors<components['schemas']['ScopedGrantPage']>()(
	v.object({
		grants: v.array(
			v.object({
				kind: v.picklist(['project', 'role', 'warehouse', 'namespace', 'table']),
				object: v.string(),
				/** The name the object was dropped under, when it is in the trash. */
				name: v.string(),
				user: v.string(),
				relation: v.string(),
				/** When the grant was made. */
				since: v.optional(v.nullable(v.string())),
				expires_at: v.optional(v.nullable(v.string())),
				/** Set on a dropped object; `expires_at` is when it can no longer be restored. */
				trashed: v.optional(v.nullable(v.object({ uuid: v.string(), expires_at: v.string() }))),
			}),
		),
		page_token: v.optional(v.nullable(v.string())),
	}),
);
export type ScopedGrantPage = v.InferOutput<typeof ScopedGrantPageSchema>;
export type ScopedGrant = ScopedGrantPage['grants'][number];
