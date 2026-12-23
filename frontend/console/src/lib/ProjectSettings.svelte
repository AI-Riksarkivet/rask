<script lang="ts" module>
	import type { SettingsItem } from '#lib/settings/SettingsMenu.svelte';

	const ITEMS: readonly SettingsItem<'labels' | 'maintenance' | 'danger'>[] = [
		{
			key: 'labels',
			title: 'Labels',
			description:
				'Anyone with modifier access to a table or a namespace of this project can attach them, to describe it and to find it by. A label grants and refuses nothing.',
		},
		{
			key: 'maintenance',
			title: 'Maintenance',
			description:
				'How the tables of this project are kept: old versions, small files and indexes.',
		},
		{
			key: 'danger',
			title: 'Protect or delete',
			description: 'What keeps the project, or takes it away.',
			danger: true,
		},
	];
</script>

<script lang="ts">
	// The Settings of a project's Overview, for its admins. The catalog neither protects nor deletes one that git declares.
	import type { ProjectSummary } from '#lib/catalog.ts';
	import { declaredInGit } from '#lib/data/DeclaredInGit.svelte';
	import ProjectLabels from '#lib/data/ProjectLabels.svelte';
	import ProjectDangerZone from '#lib/ProjectDangerZone.svelte';
	import ProjectMaintenance from '#lib/ProjectMaintenance.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { fetchProjectPolicies } from '#lib/remote/policies.api.ts';
	import SettingsMenu from '#lib/settings/SettingsMenu.svelte';

	let { detail }: { detail: ProjectSummary } = $props();

	const project = $derived(detail.project);
	const git = $derived(declaredInGit(detail));
	const gates = gatesFor(() => ({ kind: 'project', id: project }), ['can_administer']);
	const items = $derived(
		gates.may('can_administer') ? ITEMS.filter(({ danger }) => !(danger && git)) : [],
	);
</script>

<SettingsMenu of="project" {items}>
	{#snippet children(section)}
		{#if section === 'labels'}
			<ProjectLabels {project} />
		{:else if section === 'maintenance'}
			<ProjectMaintenance {project} read={fetchProjectPolicies(project)} declared={git} />
		{:else}
			<ProjectDangerZone {detail} />
		{/if}
	{/snippet}
</SettingsMenu>
