<script lang="ts">
	// Picks a person, a machine or a role. It offers a project's roles and members, the people the directory finds, and
	// always the text as typed, so that a key can be pasted. With nothing to offer it is a plain text field.
	import { onDestroy } from 'svelte';
	import type { ClassValue } from 'svelte/elements';
	import { Input } from '@ui-kit/core/input';
	import PickField, { type PickGroup, type PickRow } from '#lib/PickField.svelte';
	import {
		fetchProjectMembers,
		fetchProjectRoles,
		roleSubject,
		searchPrincipals,
	} from '#lib/remote/people.api.ts';
	import { refusalReason } from '#lib/access/levels.ts';
	import { principalKey } from '#lib/access/principal.ts';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';

	let {
		value = $bindable(''),
		label,
		name = null,
		searchable = false,
		project,
		id,
		class: className,
	}: {
		/** As the catalog takes it: a principal key, `user:<key>` or `role:<id>#assignee`. */
		value?: string;
		label: string;
		/** What to call the value, where the caller knows it: no key leads to a role's name. */
		name?: string | null;
		/** Offers the directory, which the catalog answers only to someone who may grant. */
		searchable?: boolean;
		/** Whose roles and members to offer: `null` when the reader cannot see the object's project, absent to offer
		 *  none. */
		project?: string | null;
		/** The control's id, by which a visible label names it. */
		id?: string;
		class?: ClassValue;
	} = $props();

	const gates = gatesFor(
		() => (project ? { kind: 'project', id: project } : null),
		['can_read_assignments', 'can_list_roles'],
	);
	const membersRead = gates.read('can_read_assignments', () =>
		project ? fetchProjectMembers(project) : null,
	);
	const rolesRead = gates.read('can_list_roles', () =>
		project ? fetchProjectRoles(project) : null,
	);
	const members = $derived(membersRead.current);
	const roles = $derived(rolesRead.current);

	/** The project's roles, then its members, each once. */
	const people = $derived.by((): PickRow[] => {
		const roleRows = (roles?.ok ? roles.data : []).map((r) => ({
			value: roleSubject(r),
			label: `role ${r.name}`,
		}));
		const rungs: Record<string, string[]> = {};
		for (const m of members?.ok ? members.data : []) (rungs[m.user] ??= []).push(m.relation);
		const memberRows = Object.entries(rungs)
			.filter(([user]) => !roleRows.some((r) => r.value === user))
			.map(([user, held]) => ({
				value: user,
				label: principalLabel(principalKey(user)).text,
				detail: held.join(', '),
			}));
		return [...roleRows, ...memberRows];
	});

	const peopleLoading = $derived(
		Boolean(project) && (members === undefined || roles === undefined),
	);

	/** Why the project's people are not all offered. */
	const note = $derived.by((): string | null => {
		if (project === undefined) return null;
		if (project === null) return 'This object belongs to no project you can see, so paste an id.';
		const refused: string[] = [];
		if (members !== undefined && !members.ok)
			refused.push(`its members: ${refusalReason(members.status, members.detail)}`);
		if (roles !== undefined && !roles.ok)
			refused.push(`its roles: ${refusalReason(roles.status, roles.detail)}`);
		return refused.length === 0
			? null
			: `Project ${project} does not list ${refused.join('; ')}. Paste an id for anyone else.`;
	});

	const offers = $derived(searchable || Boolean(project));

	let typed = $state('');
	/** The text searched for: what was typed, once typing has stopped for a moment. */
	let term = $state('');
	let timer: ReturnType<typeof setTimeout> | undefined;

	function search(next: string): void {
		typed = next;
		clearTimeout(timer);
		const text = next.trim();
		if (text === '') term = '';
		else timer = setTimeout(() => (term = text.length >= 2 ? text : ''), 250);
	}

	onDestroy(() => clearTimeout(timer));

	// The read and its answer are separate deriveds, because a derived does not track the state of a read that it
	// created itself.
	const directory = $derived(searchable && term !== '' ? searchPrincipals(term) : null);
	const found = $derived(directory?.current);
	// While the reader types, the last text's hits are hidden, so that Enter cannot pick one of them.
	const wanted = $derived(typed.trim().length >= 2 ? typed.trim() : '');
	const settled = $derived(term === wanted);
	const hits = $derived(settled && found?.ok ? found.data : []);
	const searching = $derived(searchable && wanted !== '' && (!settled || found === undefined));

	const text = $derived(typed.trim());
	const shownPeople = $derived(
		text === ''
			? people
			: people.filter((p) => `${p.label} ${p.value}`.toLowerCase().includes(text.toLowerCase())),
	);

	const shown = $derived(
		people.find((p) => p.value === value)?.label ??
			name ??
			(value === '' ? '' : principalLabel(principalKey(value)).text),
	);

	const groups = $derived<PickGroup[]>([
		{ heading: `Project ${project}`, rows: shownPeople },
		{
			heading: 'Directory',
			rows: hits.map((hit) => ({
				value: hit.principal,
				label: hit.display_name ?? hit.email ?? hit.principal,
				detail: hit.display_name ? (hit.email ?? undefined) : undefined,
				code: hit.principal,
			})),
		},
	]);
</script>

<span class={['flex min-w-0 flex-col gap-1', className]} data-slot="principal-field">
	{#if offers}
		<PickField
			{id}
			bind:value
			bind:typed={() => typed, search}
			{label}
			{shown}
			{groups}
			noun={{ one: 'principal', other: 'principals' }}
			placeholder={searchable ? 'Find a person, or paste a key' : 'Pick a person or role'}
			searchPlaceholder={searchable
				? 'name, email or principal key'
				: 'role, member or principal id'}
			empty="Type a name, or paste a principal key."
			loading={peopleLoading || searching}
		/>
	{:else}
		<Input
			{id}
			class="font-mono text-sm"
			placeholder="Principal key, like dex~08a8684b…"
			aria-label={label}
			bind:value
		/>
	{/if}
	{#if note}
		<span class="text-muted-foreground text-sm">{note}</span>
	{/if}
</span>
