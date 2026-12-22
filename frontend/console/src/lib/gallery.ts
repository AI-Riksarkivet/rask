import type { Me } from '#lib/api/index.ts';
import { isEstateAdmin } from '#lib/estate-admin.ts';
import type { FailedListing, Reachable, ReachableProject } from '#lib/projects.ts';

/** What `ProjectGallery.svelte` renders. */
export type GalleryData = {
	signedIn: boolean;
	/** A session exists, and the catalog could not confirm whose it is. */
	identityUnavailable: boolean;
	estateAdmin: boolean;
	canCreateProject: boolean;
	/** The caller's principal key (`<idp-id>~<user id>`), empty when the identity is not resolved. */
	meSubject: string;
	/** Whether the listings are still out. */
	pending: boolean;
	projects: ReachableProject[];
	/** The listings that did not answer; `projects` is partial when there is one. */
	failed: FailedListing[];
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
			meSubject: '',
			pending: false,
			projects: [],
			failed: [],
		};
	}
	return {
		signedIn: true,
		identityUnavailable: false,
		estateAdmin: isEstateAdmin(me),
		canCreateProject: me.can_create_project,
		meSubject: me.sub,
		pending: reachable.kind === 'pending',
		projects: reachable.kind === 'read' ? reachable.projects : [],
		failed: reachable.kind === 'read' ? reachable.failed : [],
	};
}
