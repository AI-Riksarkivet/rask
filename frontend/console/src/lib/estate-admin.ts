import { error } from '@sveltejs/kit';
import type { Me } from '#lib/api/index.ts';

/**
 * The guard in front of `/admin/**` and `/settings/**`: a 403 for anyone but an estate admin, and when the
 * catalog could not answer who they are (`me` is null).
 *
 * It only decides what the console offers, and a person can bypass it. The catalog authorizes every
 * request behind these pages.
 */
export function requireEstateAdmin(me: Me | null, area: string): Me {
	const title = `You don’t have access to ${area}`;
	if (!me)
		error(403, {
			title,
			message: `Your identity could not be confirmed, so ${area} cannot be opened.`,
		});
	if (!isEstateAdmin(me))
		error(403, {
			title,
			message: `Only estate admins can open ${area}: it needs owner on the estate root.`,
		});
	return me;
}

/** An unresolved identity is no estate admin; an auth-off catalog answers that its anonymous caller is. */
export function isEstateAdmin(me: Me | null | undefined): boolean {
	return me?.estate_admin === true;
}
