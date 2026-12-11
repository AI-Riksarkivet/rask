import { requireEstateAdmin } from '#lib/estate-admin.ts';
import type { LayoutLoad } from './$types';

// `/settings/**` — the estate's Users & roles. A LAYOUT load, so a new child page cannot be left
// ungated; the rule is `requireEstateAdmin`'s, shared with `/admin/**`. `/settings` itself is no page:
// its crumb is the Estate group's plain text.
export const load: LayoutLoad = async ({ parent }) => {
	const { me } = await parent();
	requireEstateAdmin(me, 'Users & roles');
};
