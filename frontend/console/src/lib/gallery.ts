import type { Me } from '#lib/api/index.ts';
import { isEstateAdmin } from '#lib/estate-admin.ts';
import type { Reachable, ReachableProject } from '#lib/projects.ts';

/** What `ProjectGallery.svelte` renders. */
export type GalleryData = {
	signedIn: boolean;
	/** A session exists, and the catalog could not confirm whose it is. */
	identityUnavailable: boolean;
	estateAdmin: boolean;
	canCreateProject: boolean;
	/** Whether the listing is still out. */
	pending: boolean;
	projects: ReachableProject[];
	/** Why the listing did not answer; `projects` may not be all of them then. */
	failed: string | null;
};

/** The caller's project gallery; `reachable` is null when there is no identity. */
export function galleryOf(
	me: Me | null,
	hasSession: boolean,
	reachable: Reachable | null,
): GalleryData {
	if (!me || reachable === null) {
		// Told to sign in, a person whose session stands would go round a loop: the catalog is what failed.
		return {
			signedIn: false,
			identityUnavailable: hasSession,
			estateAdmin: false,
			canCreateProject: false,
			pending: false,
			projects: [],
			failed: null,
		};
	}
	return {
		signedIn: true,
		identityUnavailable: false,
		estateAdmin: isEstateAdmin(me),
		canCreateProject: me.can_create_project,
		pending: reachable.kind === 'pending',
		projects: reachable.kind === 'read' ? reachable.projects : [],
		failed: reachable.kind === 'read' ? reachable.failed : null,
	};
}
