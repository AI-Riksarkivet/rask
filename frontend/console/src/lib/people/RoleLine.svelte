<script lang="ts">
	// Who is in a role, in one line: `alice, bob and 3 more`.
	import { principalKey } from '#lib/access/principal.ts';
	import { figure } from '#lib/plural.ts';
	import { fetchProjectRole, roleIdOf, type ProjectRole } from '#lib/remote/people.api.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';

	let {
		project,
		role,
		roles,
	}: {
		project: string;
		role: ProjectRole;
		/** Every role of the project. */
		roles: readonly ProjectRole[];
	} = $props();

	const read = $derived(fetchProjectRole({ project, role: role.id }));
	const answer = $derived(read.current);

	const line = $derived.by((): string => {
		if (answer === undefined) return read.error === undefined ? 'Reading…' : 'Not read';
		if (!answer.ok) return 'Not read';
		const names = (answer.data.assignees ?? [])
			.map(({ user }) => {
				const nested = roleIdOf(user);
				return nested === null
					? principalLabel(principalKey(user)).text
					: `role ${roles.find((r) => r.id === nested)?.name ?? nested}`;
			})
			.sort((a, b) => a.localeCompare(b));
		if (names.length === 0) return 'Nobody yet';
		const shown = names.length > 3 ? names.slice(0, 2) : names;
		const rest = names.length - shown.length;
		const last = rest > 0 ? `${figure(rest)} more` : shown.pop();
		return shown.length > 0 ? `${shown.join(', ')} and ${last}` : `${last}`;
	});
</script>

<span class="text-muted-foreground" data-testid="role-line">{line}</span>
