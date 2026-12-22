import { requireEstateAdmin } from '#lib/estate-admin.ts';
import type { LayoutLoad } from './$types';

// Checked in the layout, so that it covers every page added under `/settings`.
export const load: LayoutLoad = async ({ parent }) => {
	const { me } = await parent();
	requireEstateAdmin(me, 'Users & roles');
};
