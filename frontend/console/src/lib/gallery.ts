import type { Me } from '#lib/api/index.ts';
import { isEstateAdmin } from '#lib/estate-admin.ts';
import type { FailedListing, Reachable, ReachableProject } from '#lib/projects.ts';

// The estate's PROJECT GALLERY, mounted by `/projects` (the navbar-addressable surface). A project is
// the TOP of the hierarchy (project › warehouse › namespace › table), so the estate's list of projects
// belongs to the main menu, never inside one project-scoped page's catalog.

/** What `ProjectGallery.svelte` renders. */
export type GalleryData = {
	signedIn: boolean;
	/** A session exists but the catalog could not confirm WHO — not the same as signed out. */
	identityUnavailable: boolean;
	estateAdmin: boolean;
	/** Whether the catalog's create door would admit the caller (`can_create_project` on the estate root). */
	canCreateProject: boolean;
	/** The signed-in caller's principal key (`<idp-id>~<user id>`), prefilled into the initial-admin
	 *  field of the create dialog. Empty when there is no resolvable identity. */
	meSubject: string;
	/** Whether the listings are still out. */
	pending: boolean;
	/** The projects the caller can reach (`#lib/projects.ts`), the same answer `/` and the sidebar's
	 *  switcher read. */
	projects: ReachableProject[];
	/** The listings that did not answer: the list is then partial, and says so. */
	failed: FailedListing[];
};

/** The caller's project gallery, from the reachable projects as they stand (null: no identity). */
export function galleryOf(
	me: Me | null,
	hasSession: boolean,
	reachable: Reachable | null,
): GalleryData {
	if (!me || reachable === null) {
		// A session WITHOUT a resolvable identity is not "signed out". Telling that user to sign in
		// sends them round a loop that cannot help — they already did, and the catalog is what failed.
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
