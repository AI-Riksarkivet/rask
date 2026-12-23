<script lang="ts">
	// One row per person who can reach an object: what they can do and through what. An open row says why, draws the way,
	// and takes back a grant made on the object itself.
	import type { Snippet } from 'svelte';
	import { Check } from '@lucide/svelte';
	import { page } from '$app/state';
	import { Button } from '@ui-kit/core/button';
	import { CopyButton } from '@ui-kit/core/copy-button';
	import { SearchInput } from '@ui-kit/core/search-input';
	import * as Table from '@ui-kit/core/table';
	import { leafSegment } from '#lib/api/identifiers.ts';
	import { capitalised } from '#lib/capitalised.ts';
	import DeclaredInGit, { DECLARED_GRANT_REASON } from '#lib/data/DeclaredInGit.svelte';
	import type { GrantKind } from '#lib/data/namespace.ts';
	import Fold from '#lib/Fold.svelte';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import { roleIdOf } from '#lib/remote/people.api.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import { accessHref, projectHref, roleHref, scopeOf } from '#lib/scope.ts';
	import { endsInWords } from './levels.ts';
	import OneWay from './OneWay.svelte';
	import OpeningRow from './OpeningRow.svelte';
	import { machineDescription, machineOf } from './principal-names.ts';
	import { principalKey } from './principal.ts';
	import type { Reach } from './reach.api.ts';
	import { rungNoun, takenBackHere } from './rungs.ts';
	import {
		alsoWords,
		doInWords,
		holdsWords,
		idleWords,
		ownName,
		pathOf,
		reasonWords,
		roleWords,
		throughWords,
	} from './way-words.ts';
	import {
		ABILITIES,
		idleGrants,
		POWERS,
		powersOf,
		unexplained,
		type Ability,
		type Person,
		type StoredGrant,
		type Way,
	} from './ways.ts';

	let {
		kind,
		people,
		reach,
		ontakeback,
		action,
	}: {
		kind: GrantKind;
		people: readonly Person[];
		reach: Reach;
		/** Asks whether to take a grant on this object back; `null` when the reader may not. */
		ontakeback: ((grant: StoredGrant) => void) | null;
		/** Stands at the end of the line above the list. */
		action: Snippet;
	} = $props();

	const HEADS: Readonly<Record<Ability, string>> = {
		see: 'See',
		read: 'Read',
		write: 'Write',
		manage: 'Manage',
		maintain: 'Maintain',
		give: 'Give access',
	};
	/** What the columns mean where their names do not say it. */
	const MEANS: Readonly<Record<GrantKind, string>> = {
		table:
			'Manage is to rename, restore, label and drop it. Maintain is to compact it and update its indexes.',
		namespace:
			'Read and Write are the rows of its tables. Manage is to rename, label and drop it and what is in it. Maintain is to compact its tables and update their indexes.',
		warehouse:
			'Read and Write are the rows of its tables. Manage is to rename, label and drop what is in it, not the warehouse. Maintain is to compact its tables and update their indexes.',
		project:
			'Read, Write, Manage and Maintain are for everything in its warehouses. Give access is to its members, its roles or its grants.',
	};
	/** A list longer than this gets a field to find a person with. */
	const FIND_FROM = 9;
	const SHOWN_AT_FIRST = 50;

	const me = $derived(page.data.me?.sub);
	const facts = $derived(reach.facts);
	const nameOf = (key: string): string => principalLabel(key).text;

	/** What a person sees the object through, where that is a grant on something in it. */
	const inside = $derived(
		new Map(
			reach.inside.map((g) => [
				principalKey(g.user),
				`${rungNoun(g.relation)} of ${g.kind} ${leafSegment(g.name)}`,
			]),
		),
	);
	/** Whether a grant on something in the container is all that shows it to them. */
	const seesItOnly = (person: Person): boolean =>
		(kind === 'warehouse' || kind === 'namespace') &&
		person.ways.length === 0 &&
		person.can.size === 1 &&
		person.can.has('see') &&
		(inside.has(person.key) || reach.unread.length === 0);

	const sorted = $derived(
		[...people].sort(
			(a, b) => b.can.size - a.can.size || nameOf(a.key).localeCompare(nameOf(b.key)),
		),
	);
	const passing = $derived(sorted.filter(seesItOnly));
	const reaching = $derived(sorted.filter((person) => !seesItOnly(person)));
	const idle = $derived(idleGrants(facts, people));

	let wanted = $state('');
	let all = $state(false);
	const found = $derived.by(() => {
		const text = wanted.trim().toLowerCase();
		return text === ''
			? reaching
			: reaching.filter((p) => `${nameOf(p.key)} ${p.key}`.toLowerCase().includes(text));
	});
	const shown = $derived(all ? found : found.slice(0, SHOWN_AT_FIRST));

	let open = $state<string | null>(null);

	/** Where a right comes from that no grant shown explains. */
	const elsewhere = $derived(
		reach.unread.length > 0
			? 'a grant that is not visible to you'
			: kind === 'warehouse' || kind === 'namespace'
				? 'a grant on something in it'
				: 'a grant that is not shown here',
	);
	const hidden = (person: Person): string | null => {
		const missing = unexplained(person, facts);
		if (missing.length === 0) return null;
		const below = missing.every((power) => power === 'see') ? inside.get(person.key) : undefined;
		const by = below === undefined ? elsewhere : `their grant as ${below}`;
		return `What lets them ${doInWords(missing, 'it')} is ${by}.`;
	};
	const through = (person: Person): string => {
		const [first] = person.ways;
		if (first === undefined)
			return person.can.size === 0 && person.ended.length > 0
				? 'nothing, their grant ended'
				: elsewhere;
		const by = throughWords(first, facts);
		return unexplained(person, facts).length === 0 ? by : `${by}, and ${elsewhere}`;
	};
	/** The one reason a row opens with. */
	function reason({ key }: Person, way: Way): string {
		const person = { key, name: nameOf(key) };
		return way.gives.length === 0
			? `${reasonWords(person, null, way, facts)} By itself that lets them do nothing here.`
			: reasonWords(person, doInWords(way.gives, `this ${kind}`), way, facts);
	}
	/** A further grant that reaches them, and what it adds to those before it, which give more. */
	function further(person: Person, at: number): string {
		const way = person.ways[at];
		if (way === undefined) return '';
		const before = powersOf(person.ways.slice(0, at), facts);
		const after = powersOf(person.ways.slice(0, at + 1), facts);
		const adds = POWERS.filter((p) => after.has(p) && !before.has(p) && person.can.has(p));
		const [they, are] = machineOf(person.key) === null ? ['they', 'They are'] : ['it', 'It is'];
		const what =
			adds.length === 0
				? 'That adds nothing to it.'
				: `With that ${they} can also ${doInWords(adds, 'it')}.`;
		return `${are} also ${holdsWords(way, facts)}. ${what}`;
	}
</script>

{#snippet verdict(person: Person, ability: Ability)}
	{#if person.can.has(ability)}
		<Check size={15} class="inline" aria-hidden="true" /><span class="sr-only">yes</span>
	{:else if ability === 'write' && person.can.has('create')}
		<span class="text-muted-foreground text-xs whitespace-normal">new tables</span>
	{:else}
		<span class="text-muted-foreground/60" aria-hidden="true">–</span><span class="sr-only">no</span
		>
	{/if}
{/snippet}

{#snippet takeBack(grant: StoredGrant, role: string | null)}
	{#if grant.declared}
		<DeclaredInGit reason={DECLARED_GRANT_REASON} />
	{:else if ontakeback !== null && grant.at === 0 && takenBackHere(kind, grant.rung)}
		<Button variant="secondary" size="xs" onclick={() => ontakeback(grant)}>
			{role === null ? `Take back ${rungNoun(grant.rung)}` : `Take back from role ${role}`}
		</Button>
	{/if}
{/snippet}

{#snippet where(way: Way)}
	{@const level = facts.levels[way.grant.at]}
	{@const role = way.roles[0]}
	{@const above = level && accessHref(scopeOf(page.params), level.kind, level.id)}
	{#if role !== undefined && reach.project !== null}
		<Link class={TEXT_LINK} href={roleHref(reach.project, role)}>Who is in the role</Link>
	{/if}
	{#if level?.kind === 'project'}
		<Link class={TEXT_LINK} href={projectHref(level.id, role === undefined ? 'members' : 'access')}>
			{role === undefined ? 'Members' : 'Access'} of project {level.id}
		</Link>
	{:else if level && above && way.grant.at > 0}
		<Link class={TEXT_LINK} href={above}>
			Access of {level.kind}
			{ownName(level)}
		</Link>
	{/if}
{/snippet}

<div class="flex flex-wrap items-center justify-between gap-3">
	<p class="m-0">
		{reach.truncated ? 'At least ' : ''}{reaching.length} can reach this {kind}. Open a row to see
		why.
	</p>
	{@render action()}
</div>

{#if reaching.length >= FIND_FROM}
	<SearchInput bind:value={wanted} label="Find a person" />
{/if}

<Table.Root class="text-sm" aria-label="Who can do what on this {kind}">
	<Table.Header>
		<Table.Row class="hover:bg-transparent">
			<Table.Head class="min-w-44">Person</Table.Head>
			{#each ABILITIES as ability (ability)}
				<Table.Head class="w-16 px-1.5 text-center">{HEADS[ability]}</Table.Head>
			{/each}
			<Table.Head>Through</Table.Head>
			<Table.Head class="w-8"><span class="sr-only">Why</span></Table.Head>
		</Table.Row>
	</Table.Header>
	<Table.Body>
		{#each shown as person (person.key)}
			{@const label = principalLabel(person.key)}
			{@const machine = machineOf(person.key)}
			{@const also = alsoWords(person)}
			<OpeningRow
				key={person.key}
				label="Why {label.text} can reach this {kind}"
				columns={ABILITIES.length + 3}
				opened={open === person.key}
				ontoggle={() => (open = open === person.key ? null : person.key)}
			>
				<Table.Cell class="whitespace-normal">
					<span class="[overflow-wrap:anywhere]" title={label.title}>{label.text}</span>
					{#if person.key === me}<span class="text-muted-foreground">(you)</span>{/if}
					{#if machine}<span class="text-muted-foreground block text-xs">service account</span>{/if}
					{#if also.length > 0}
						<span class="text-muted-foreground block text-xs">{also.join(', ')}</span>
					{/if}
				</Table.Cell>
				{#each ABILITIES as ability (ability)}
					<Table.Cell class="px-1.5 text-center">
						{@render verdict(person, ability)}
					</Table.Cell>
				{/each}
				<Table.Cell class="text-muted-foreground whitespace-normal">
					{capitalised(through(person))}
					{#if person.ways.length > 1}
						<span title="{person.ways.length} grants reach them">+{person.ways.length - 1}</span>
					{/if}
				</Table.Cell>
				{#snippet why()}
					{#each person.ways as way, i (way.grant)}
						{@const role = way.roles.at(-1)}
						<OneWay
							text={i === 0 ? reason(person, way) : further(person, i)}
							grant={way.grant}
							steps={i === 0 ? pathOf({ key: person.key, name: label.text }, way, facts) : null}
						>
							{@render where(way)}
							{@render takeBack(
								way.grant,
								role === undefined ? null : roleWords(role, facts.roles),
							)}
						</OneWay>
					{/each}
					{#each person.ended as grant (grant)}
						<p class="m-0 flex flex-wrap items-center gap-3">
							Their grant as {rungNoun(grant.rung)}
							{endsInWords(grant.expiresAt, Date.now())}.
							{@render takeBack(grant, null)}
						</p>
					{/each}
					{#if hidden(person)}<p class="m-0">{hidden(person)}</p>{/if}
					<p class="text-muted-foreground m-0 flex flex-wrap items-center gap-1 text-xs">
						{machine ? machineDescription(machine) : 'Signs in as'}
						<span class="font-mono [overflow-wrap:anywhere] select-all">{person.key}</span>
						<CopyButton value={person.key} label={person.key} />
					</p>
				{/snippet}
			</OpeningRow>
		{:else}
			<Table.Row class="hover:bg-transparent">
				<Table.Cell colspan={ABILITIES.length + 3} class="text-muted-foreground">
					{wanted.trim() === '' ? `Nobody can reach this ${kind}.` : `Nobody by that name.`}
				</Table.Cell>
			</Table.Row>
		{/each}
	</Table.Body>
</Table.Root>

{#if found.length > shown.length}
	<div>
		<Button variant="secondary" size="sm" onclick={() => (all = true)}>
			Show all {found.length}
		</Button>
	</div>
{/if}

<p class="text-muted-foreground m-0 max-w-[72ch] text-xs">{MEANS[kind]}</p>

{#each idle as grant (grant)}
	{@const role = roleIdOf(grant.subject) ?? ''}
	<p class="m-0 flex flex-wrap items-center gap-3">
		{idleWords(grant, facts, Date.now())}
		{@render takeBack(grant, roleWords(role, facts.roles))}
	</p>
{/each}

{#if passing.length > 0}
	<Fold
		label="{passing.length} more only {passing.length === 1
			? 'sees'
			: 'see'} this {kind}, through a grant on something in it"
	>
		<ul class="m-0 mt-1.5 flex list-none flex-col gap-1 p-0 pl-[1.125rem]">
			{#each passing as person (person.key)}
				{@const label = principalLabel(person.key)}
				<li>
					<span title={label.title ?? person.key}>{label.text}</span>
					{#if inside.has(person.key)}
						<span class="text-muted-foreground">{inside.get(person.key)}</span>
					{/if}
				</li>
			{/each}
		</ul>
	</Fold>
{/if}
