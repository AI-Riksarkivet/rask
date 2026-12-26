<script lang="ts">
	// What a project's Settings hold, in words: its maintenance policy and the labels it defines. Each is asked for only
	// where the reader may read it.
	import { failedInWords } from '#lib/failed-in-words.ts';
	import { seesAsMember, type ProjectSummary } from '#lib/catalog.ts';
	import { fetchLabelDefinitions } from '#lib/data/remote/labels.api.ts';
	import { keptInWords } from '#lib/policies.ts';
	import { figure, plural } from '#lib/plural.ts';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { fetchProjectPolicies } from '#lib/remote/policies.api.ts';

	let { detail }: { detail: ProjectSummary } = $props();

	const project = $derived(detail.project);
	const NAMED = 12;

	const gates = gatesFor(() => ({ kind: 'project', id: project }), ['can_administer']);
	const policiesRead = gates.read('can_administer', () => fetchProjectPolicies(project));
	const policies = $derived(policiesRead.current);
	const maintenance = $derived.by((): string => {
		if (policies === undefined) return 'Reading…';
		if (!policies.ok)
			return policies.status === 403 || policies.status === 404
				? 'Shown to the admins of this project'
				: `Could not be read: ${failedInWords(policies)}`;
		const own = policies.data.policies.find((p) => p.kind === 'project' && p.id === project);
		const others = policies.data.policies.filter((p) => p.kind !== 'project').length;
		const apart =
			others === 0
				? ''
				: `, except ${plural(others, 'table or namespace', 'tables and namespaces')} with a policy of ${others === 1 ? 'its' : 'their'} own`;
		if (own === undefined) return `Follows the estate’s own policy${apart}`;
		const kept = keptInWords(own).replace(/\.$/, '');
		return `Has its own policy${apart}. ${own.compact_enabled ? '' : 'Maintenance is off. '}${kept}`;
	});

	const labelsRead = $derived(seesAsMember(detail) ? fetchLabelDefinitions(project) : null);
	const definitions = $derived(labelsRead?.current);
	const labels = $derived.by((): string => {
		if (labelsRead === null) return 'Shown to the members of this project';
		if (definitions === undefined) return 'Reading…';
		if (!definitions.ok) return `Could not be read: ${failedInWords(definitions)}`;
		const names = definitions.data.map((d) => d.name).toSorted((a, b) => a.localeCompare(b));
		if (names.length === 0) return 'None defined yet';
		const rest = names.length - NAMED;
		return names.slice(0, NAMED).join(', ') + (rest > 0 ? ` and ${figure(rest)} more` : '');
	});
</script>

<dl class="m-0 grid grid-cols-[auto_minmax(0,1fr)] gap-x-6 gap-y-2 text-sm">
	<dt class="text-muted-foreground">Maintenance</dt>
	<dd class="m-0" data-testid="project-maintenance-fact">{maintenance}</dd>
	<dt class="text-muted-foreground">Labels</dt>
	<dd class="m-0" data-testid="project-labels-fact">{labels}</dd>
</dl>
