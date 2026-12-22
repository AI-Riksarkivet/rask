import * as v from 'valibot';
import { upstreamJSON } from './client.ts';
import type { components } from './generated/catalog.ts';
import { mirrors } from './mirrors.ts';

export const MeProjectSchema = mirrors<components['schemas']['MeProject']>()(
	v.object({
		project: v.string(),
		role: v.picklist(['admin', 'member']),
	}),
);

/** The caller, as `GET /management/v1/me` answers. With OpenFGA off it answers `estate_admin: true` and no
 *  projects; during an OpenFGA outage `projects` may be empty. */
export const MeSchema = mirrors<components['schemas']['MeResponse']>()(
	v.object({
		sub: v.string(),
		name: v.nullable(v.string()),
		email: v.nullable(v.string()),
		estate_admin: v.boolean(),
		can_create_project: v.boolean(),
		projects: v.array(MeProjectSchema),
	}),
);

export type MeProject = v.InferOutput<typeof MeProjectSchema>;
export type Me = v.InferOutput<typeof MeSchema>;

/** Short, because the root layout waits for it. */
const ME_TIMEOUT_MS = 5000;

/** Fetch the caller's identity. Answers `null` on any failure, no token included, and never throws. */
export async function fetchMe(opts: {
	catalogUrl: string;
	accessToken?: string | null | undefined;
	fetchFn?: typeof fetch;
	timeoutMs?: number;
}): Promise<Me | null> {
	const { catalogUrl, accessToken, fetchFn, timeoutMs = ME_TIMEOUT_MS } = opts;
	if (!accessToken) return null;
	const res = await upstreamJSON({
		fetch: fetchFn,
		base: catalogUrl.replace(/\/$/, ''),
		path: '/management/v1/me',
		bearer: accessToken,
		timeoutMs,
		upstream: 'catalog',
	});
	if (!res.ok) return null;
	const me = v.safeParse(MeSchema, res.data);
	return me.success ? me.output : null;
}
