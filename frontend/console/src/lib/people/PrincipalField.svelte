<script lang="ts">
	// Picks a person, a machine or a role. It offers a project's roles and members, the people the directory finds, and
	// always the text as typed, so that a key can be pasted. With nothing to offer it is a plain text field.
	import { onDestroy } from 'svelte';
	import * as Combobox from '@ui-kit/core/combobox';
	import { Input } from '@ui-kit/core/input';
	import {
		fetchProjectMembers,
		fetchProjectRoles,
		roleSubject,
		searchPrincipals,
	} from '#lib/remote/people.api.ts';
	import { refusalReason } from '#lib/access/levels.ts';

	let {
		value = $bindable(''),
		label,
		searchable = false,
		project,
	}: {
		/** As the catalog takes it: a principal key, `user:<key>` or `role:<id>#assignee`. */
		value?: string;
		label: string;
		/** Offers the directory, which the catalog answers only to someone who may grant. */
		searchable?: boolean;
		/** Whose roles and members to offer: `null` when the reader cannot see the object's project, absent to offer
		 *  none. */
		project?: string | null;
	} = $props();

	type Row = { value: string; label: string; detail?: string };

	const membersRead = $derived(project ? fetchProjectMembers(project) : null);
	const rolesRead = $derived(project ? fetchProjectRoles(project) : null);
	const members = $derived(membersRead?.current);
	const roles = $derived(rolesRead?.current);

	/** The project's roles, then its members, each once. */
	const people = $derived.by((): Row[] => {
		const roleRows = (roles?.ok ? roles.data : []).map((r) => ({
			value: roleSubject(r),
			label: `role ${r.name}`,
		}));
		const rungs: Record<string, string[]> = {};
		for (const m of members?.ok ? members.data : []) (rungs[m.user] ??= []).push(m.relation);
		const memberRows = Object.entries(rungs)
			.filter(([user]) => !roleRows.some((r) => r.value === user))
			.map(([user, held]) => ({ value: user, label: `${user} · ${held.join(', ')}` }));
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

	let open = $state(false);
	let typed = $state('');
	/** The text searched for: what was typed, once typing has stopped for a moment. */
	let term = $state('');
	let timer: ReturnType<typeof setTimeout> | undefined;

	function search(next: string): void {
		typed = next;
		clearTimeout(timer);
		const text = next.trim();
		timer = setTimeout(() => (term = text.length >= 2 ? text : ''), 250);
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

	const shown = $derived(people.find((p) => p.value === value)?.label ?? value);

	function choose(next: string): void {
		clearTimeout(timer);
		value = next;
		typed = '';
		term = '';
		open = false;
	}
</script>

<span class="flex min-w-0 flex-[1_1_260px] flex-col gap-1" data-slot="principal-field">
	{#if offers}
		<Combobox.Root bind:open>
			<Combobox.Trigger aria-label={label} class={['w-full', { 'font-mono': shown === value }]}>
				{#if shown}{shown}{:else}<span class="text-muted-foreground"
						>{searchable ? 'Find a person, or paste a key' : 'Pick a person or role'}</span
					>{/if}
			</Combobox.Trigger>
			<Combobox.Content
				shouldFilter={false}
				label={`${label}: search`}
				noun={{ one: 'principal', other: 'principals' }}
				class="min-w-80"
			>
				<Combobox.Input
					bind:value={() => typed, search}
					placeholder={searchable ? 'name, email or principal key' : 'role, member or principal id'}
				/>
				{#if peopleLoading || searching}
					<Combobox.Loading>Searching…</Combobox.Loading>
				{:else if text === '' && shownPeople.length === 0}
					<Combobox.Empty>Type a name, or paste a principal key.</Combobox.Empty>
				{/if}
				<Combobox.List>
					{#if shownPeople.length > 0}
						<Combobox.Group heading={`Project ${project}`}>
							{#each shownPeople as person (person.value)}
								<Combobox.Item value={person.value} onSelect={() => choose(person.value)}>
									{person.label}
								</Combobox.Item>
							{/each}
						</Combobox.Group>
					{/if}
					{#if hits.length > 0}
						<Combobox.Group heading="Directory">
							{#each hits as hit (hit.principal)}
								<Combobox.Item
									value={`directory:${hit.principal}`}
									onSelect={() => choose(hit.principal)}
								>
									<span>{hit.display_name ?? hit.principal}</span>
									{#if hit.email}<span class="text-muted-foreground">{hit.email}</span>{/if}
									<span class="text-muted-foreground ms-auto font-mono text-xs"
										>{hit.principal}</span
									>
								</Combobox.Item>
							{/each}
						</Combobox.Group>
					{/if}
					{#if text !== ''}
						<Combobox.Item value={`typed:${text}`} onSelect={() => choose(text)}>
							Use <span class="font-mono">{text}</span>
						</Combobox.Item>
					{/if}
				</Combobox.List>
			</Combobox.Content>
		</Combobox.Root>
	{:else}
		<Input
			class="font-mono text-[0.8125rem]"
			placeholder="principal key, like dex~08a8684b…"
			aria-label={label}
			bind:value
		/>
	{/if}
	{#if note}
		<span class="text-muted-foreground text-[0.8125rem]">{note}</span>
	{/if}
</span>
