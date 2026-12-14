<script lang="ts">
	// Who a member, an assignment, a grant or a check is about: the console's one person picker, the
	// design system's combobox (`@riksarkivet/ui/combobox`). It offers, as the caller asks, the project's
	// roles and members as the catalog names them, and the principal directory for a reader the catalog
	// lets search it (whoever may grant): by name, email or key. Whatever is typed is offered as itself
	// too, so a principal key pasted (`dex~<sub>`, `kubernetes~…`) or a userset (`role:<id>#assignee`) is
	// always a choice. With nothing to offer (no directory, no project), it is a plain field for that key.
	// The value is what the doors take back verbatim: a member's stored `user:<principal>`, a role's
	// `role:<id>#assignee`, a found principal's key, or the text typed. A read or search the catalog
	// refuses offers nothing of its own, and a refused people read says why on one line.
	import { onDestroy } from 'svelte';
	import * as Combobox from '@riksarkivet/ui/combobox';
	import { Input } from '@riksarkivet/ui/input';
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
		/** The principal key, user string or userset the form sends. */
		value?: string;
		/** The field's accessible name ("Member to add", "Grant to"). */
		label: string;
		/** Whether to offer the directory: the reader may grant here. */
		searchable?: boolean;
		/** The project whose roles and members are offered; `null` when the object belongs to none the
		 *  reader can name (said on one line); absent when none is offered. */
		project?: string | null;
	} = $props();

	type Row = { value: string; label: string; detail?: string };

	const membersRead = $derived(project ? fetchProjectMembers(project) : null);
	const rolesRead = $derived(project ? fetchProjectRoles(project) : null);
	const members = $derived(membersRead?.current);
	const roles = $derived(rolesRead?.current);

	/** The project's roles, then its members, one row per subject; a subject holding both rungs is one
	 *  row naming both. */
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

	/** Why the project's people are not all offered, or `null` when both reads answered. */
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

	/** A list to pick from: the directory, or a project's people (offered even before, or without, any
	 *  answer, so the field is the same control however the reads go). */
	const offers = $derived(searchable || Boolean(project));

	let open = $state(false);
	/** What is typed in the search field. */
	let typed = $state('');
	/** The text searched, settled a moment after typing stops, so a word typed asks once. */
	let term = $state('');
	let timer: ReturnType<typeof setTimeout> | undefined;

	function search(next: string): void {
		typed = next;
		clearTimeout(timer);
		const text = next.trim();
		timer = setTimeout(() => (term = text.length >= 2 ? text : ''), 250);
	}

	onDestroy(() => clearTimeout(timer));

	// The read and its answer are two deriveds: state a derived creates is not tracked by that same
	// derived, so one that created the read and read its answer would never see the answer land.
	const directory = $derived(searchable && term !== '' ? searchPrincipals(term) : null);
	const found = $derived(directory?.current);
	// Hits are for the text typed only once typing has settled on it: until then the last text's hits are
	// gone, so Enter never picks someone the new text would not find.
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

	/** What the trigger shows: the chosen row's words, else the value as typed. */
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
