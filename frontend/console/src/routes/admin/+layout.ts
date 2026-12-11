import { requireEstateAdmin } from '#lib/estate-admin.ts';
import type { LayoutLoad } from './$types';

// `/admin/**` — the estate's Events. A LAYOUT load, so a new child page cannot be left ungated; the rule is
// `requireEstateAdmin`'s, shared with `/settings/**`.
export const load: LayoutLoad = async ({ parent }) => {
	const { me } = await parent();
	requireEstateAdmin(me, 'Events');
	return { estateAdmin: true };
};
