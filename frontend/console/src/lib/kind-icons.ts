import {
	Bot,
	CircleUserRound,
	Cog,
	Database,
	Folder,
	FolderKanban,
	Landmark,
	Users,
	Warehouse,
} from '@lucide/svelte';
import type { Component } from 'svelte';

/** The one icon of each kind of thing the console names, wherever it is drawn. */
export const KIND_ICONS = {
	person: CircleUserRound,
	account: Bot,
	role: Users,
	estate: Landmark,
	project: FolderKanban,
	warehouse: Warehouse,
	namespace: Folder,
	table: Database,
	job: Cog,
} as const satisfies Record<string, Component>;
