<script lang="ts">
	// Who a grant or a check is about: one of the project's members or roles, each named as the catalog
	// answers it, or an id pasted for anyone else (a principal key such as `dex~<sub>` or
	// `kubernetes~…`). The value is the FGA user string the access doors take back verbatim: a member's
	// stored `user:<principal>`, a role's `role:<id>#assignee`, or the pasted text. A members or roles read
	// the catalog refuses leaves paste, and one line says why.
	import { Input } from '@riksarkivet/ui/input';
	import { Select } from '@riksarkivet/ui/select';
	import { fetchProjectMembers, fetchProjectRoles, roleSubject } from '#lib/remote/people.api.ts';
	import { refusalReason } from '../levels.ts';

	let {
		project,
		value = $bindable(''),
		label,
	}: {
		/** The project whose people are offered; `null` when the object belongs to none the reader can
		 *  name, which leaves paste alone. */
		project: string | null;
		value?: string;
		/** The picker's accessible name ("Check for", "Grant to"). */
		label: string;
	} = $props();

	// No FGA user string is a bare word: each is `<type>:<id>` or a `~`-joined principal key.
	const PASTE = 'paste';

	const membersRead = $derived(project === null ? null : fetchProjectMembers(project));
	const rolesRead = $derived(project === null ? null : fetchProjectRoles(project));
	const members = $derived(membersRead?.current);
	const roles = $derived(rolesRead?.current);

	const options = $derived.by(() => {
		const roleRows = (roles?.ok ? roles.data : []).map((r) => ({
			value: roleSubject(r),
			label: `role ${r.name}`,
		}));
		// A subject holding both tenancy rungs is one choice naming both; a role is offered as a role.
		const rungs: Record<string, string[]> = {};
		for (const m of members?.ok ? members.data : []) (rungs[m.user] ??= []).push(m.relation);
		const memberRows = Object.entries(rungs)
			.filter(([user]) => !roleRows.some((r) => r.value === user))
			.map(([user, held]) => ({ value: user, label: `${user} · ${held.join(', ')}` }));
		return [...roleRows, ...memberRows, { value: PASTE, label: 'Paste an id…' }];
	});

	/** Why the project's people are not all offered, or `null` when both reads answered. */
	const note = $derived.by((): string | null => {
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

	let choice = $state('');
	let pasted = $state('');
	const loading = $derived(project !== null && (members === undefined || roles === undefined));
	// With nothing to pick from once both reads are in, paste is the only way and shows at once.
	const pasting = $derived(choice === PASTE || (!loading && options.length === 1));

	function pick(next: string): void {
		choice = next;
		value = next === PASTE ? pasted.trim() : next;
	}
	function paste(next: string): void {
		pasted = next;
		value = next.trim();
	}
</script>

<span data-slot="principal-picker" class="contents">
	{#if options.length > 1}
		<Select
			bind:value={() => choice, pick}
			ariaLabel={label}
			placeholder="person or role…"
			{options}
		/>
	{/if}
	{#if pasting}
		<Input
			class="min-w-0 flex-[1_1_220px] font-mono text-xs"
			placeholder="principal id, like dex~08a8684b… or role:<id>#assignee"
			aria-label={`${label}: principal id`}
			bind:value={() => pasted, paste}
		/>
	{/if}
	{#if note}
		<span class="text-muted-foreground basis-full text-[11px]">{note}</span>
	{/if}
</span>
