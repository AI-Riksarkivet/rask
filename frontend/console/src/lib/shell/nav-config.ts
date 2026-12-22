import type { Database } from '@lucide/svelte';
import type { Snippet } from 'svelte';

/** Every Lucide icon has this type. */
export type IconComponent = typeof Database;

/** A write the reader made and how it ended. `status` is 0 when the service could not be reached and `null` when the
 *  write failed before any answer. */
export type ActivityEntryLike = {
	id: string;
	label: string;
	at: number;
	/** The principal keys that the label names. */
	principals?: readonly string[];
} & ({ ok: true } | { ok: false; status: number | null; detail: string });

/** What the bell shows. */
export type ActivityFeed = {
	/** Newest first. */
	entries: readonly ActivityEntryLike[];
	/** How many entries were added since the panel was last opened. */
	unread: number;
	/** Must mark every entry as seen. */
	onopen?: () => void;
	onclear?: () => void;
	/** Draws a principal key. */
	principal?: Snippet<[string]>;
};

/** A row of the sidebar. */
export type PageNavLeaf = {
	title: string;
	/** From the root, such as `/projects/acme/access`. */
	href: string;
	/** Whether the row is the current one, given the full path. */
	match: (p: string) => boolean;
	icon?: IconComponent;
	/** One level only: the children of a child are not drawn. */
	children?: PageNavLeaf[];
	/** Why the reader cannot open the page, in one sentence. The row is then disabled and shows this. It does not protect
	 *  the page. */
	unavailable?: string;
	/** Drawn beneath the row where the sidebar is a sheet, which has no room for a column beside the page. */
	below?: Snippet;
};

/** A column between the menu and the page. */
export type PagePane = { title: string; content: Snippet };

export type PageNavGroup = {
	/** Without it the rows have no heading and cannot be collapsed. */
	label?: string;
	items: PageNavLeaf[];
	/** Holds until the reader opens or closes the group. A group with the current page starts open anyway. */
	defaultCollapsed?: boolean;
};

export type PageNav = {
	groups: PageNavGroup[];
	/** Stays at the bottom while the groups scroll. */
	footer?: PageNavGroup;
};

export type NavUser = { name: string; email?: string; initials?: string };
