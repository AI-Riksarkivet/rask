<script lang="ts">
	// Everything one person or account holds, by a grant of their own or through a role, and the one action that takes all
	// of their own away. The address names the person, as `?person=`, and without it this is the reader. Only an estate
	// admin may read it.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import * as Field from '@ui-kit/core/field';
	import { Spinner } from '@ui-kit/core/spinner';
	import * as Table from '@ui-kit/core/table';
	import { UserX } from '@lucide/svelte';
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import { capitalised } from '#lib/capitalised.ts';
	import ConfirmByName from '#lib/ConfirmByName.svelte';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import PrincipalField from '#lib/people/PrincipalField.svelte';
	import { plural } from '#lib/plural.ts';
	import { fetchAccessModel, offboardPrincipal } from '#lib/remote/access.api.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import { accessHref, projectHref } from '#lib/scope.ts';
	import { writeFailed } from '#lib/write-failed.ts';
	import { kindWords } from './asked-words.ts';
	import { fetchHeld, type HeldGrant } from './held.api.ts';
	import { kindRank, levelName, refusalReason } from './levels.ts';
	import { isPrincipalKey } from './principal-names.ts';
	import { principalKey, storeSubject } from './principal.ts';
	import { graphHref, personHref } from './question.ts';
	import { rungNoun } from './rungs.ts';
	import Since from './Since.svelte';
	import { timeBoxLabel } from './time-box.ts';
	import { roleIdInShort } from './way-words.ts';

	const me = $derived(page.data.me?.sub ?? '');
	const person = $derived(page.url.searchParams.get('person') ?? me);
	const named = $derived(isPrincipalKey(person));
	const label = $derived(named ? principalLabel(person).text : person);

	const read = $derived(named ? fetchHeld(person) : null);
	const held = $derived(read?.current?.held);
	const modelRead = fetchAccessModel();
	const conditions = $derived(modelRead.current?.ok ? modelRead.current.data.conditions : {});

	/** Everything they hold on one object. */
	type HeldOn = {
		object: string;
		kind: string;
		path: string;
		href: string | null;
		/** Why the object is shown by its id, where it is. */
		unnamed: string | null;
		grants: HeldGrant[];
	};
	const objects = $derived.by((): HeldOn[] => {
		if (!held?.ok) return [];
		const { grants, roles } = held.data;
		return [...Map.groupBy(grants, ({ tuple }) => tuple.object)]
			.map(([object, on]): HeldOn => {
				const kind = object.slice(0, object.indexOf(':'));
				const id = object.slice(kind.length + 1);
				const name = on[0]?.tuple.name ?? null;
				const role = kind === 'role' ? roles.get(id) : undefined;
				if (role !== undefined)
					return {
						object,
						kind,
						path: role.name === null ? id : `${role.project} › ${role.name}`,
						href: role.project === null ? null : projectHref(role.project, 'roles'),
						unnamed: role.unnamed === null ? null : `Its name could not be read: ${role.unnamed}.`,
						grants: on,
					};
				const byUuid = name === null && (kind === 'table' || kind === 'namespace');
				return {
					object,
					kind,
					path: levelName({ kind, id: name ?? id }),
					href: byUuid ? null : accessHref(null, kind, name ?? id),
					unnamed: byUuid ? 'The catalog gave no name for it: it may be dropped.' : null,
					grants: on,
				};
			})
			.sort((a, b) => kindRank(a.kind) - kindRank(b.kind) || a.path.localeCompare(b.path));
	});

	const own = $derived(held?.ok ? held.data.grants.filter((g) => g.roles.length === 0) : []);
	const partial = $derived(held?.ok === true && held.data.partial);
	/** `3 grants of their own and 2 through a role`. */
	const summary = $derived.by((): string => {
		const all = held?.ok ? held.data.grants.length : 0;
		const through = all - own.length;
		const mine = `${plural(own.length, 'grant')} of their own`;
		if (through === 0) return mine;
		return own.length === 0
			? `${plural(through, 'grant')} through a role`
			: `${mine} and ${through} through a role`;
	});

	const levelOf = ({ tuple }: HeldGrant): string => {
		const window = timeBoxLabel(tuple.condition, conditions);
		const level = tuple.relation === 'assignee' ? 'member' : rungNoun(tuple.relation);
		return window ? `${level} ${window}` : level;
	};
	const throughOf = ({ roles }: HeldGrant): string => {
		const last = roles.at(-1);
		if (last === undefined) return 'their own grant';
		return `role ${(held?.ok && held.data.roles.get(last)?.name) || roleIdInShort(last)}`;
	};

	function choose(value: string): void {
		done = null;
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- a query on the current page
		void goto(personHref(principalKey(value.trim())), { reset: false });
	}

	let open = $state(false);
	let busy = $state(false);
	let refusal = $state<string | null>(null);
	/** What the last removal did, and to whom. */
	let done = $state.raw<{ person: string; revoked: number } | null>(null);

	async function takeAway(): Promise<void> {
		if (busy) return;
		const target = person;
		busy = true;
		refusal = null;
		try {
			const result = await offboardPrincipal(target);
			if (result.ok) {
				done = { person: target, revoked: result.data.revoked };
				open = false;
			} else
				refusal = writeFailed(result, {
					act: 'take back all that they hold',
					maybe: 'some grants may already be taken back',
					rule: 'only an estate admin may',
					repeatable: true,
				});
			fetchHeld.refreshIfRead(target);
		} finally {
			busy = false;
		}
	}
</script>

<section class="flex flex-col gap-4 text-sm" aria-label="What one person holds">
	<Field.Root label="Person or account" class="max-w-xl">
		{#snippet children({ id })}
			<PrincipalField {id} bind:value={() => person, choose} label="Person or account" searchable />
		{/snippet}
	</Field.Root>

	{#if done !== null && done.person === person}
		<Alert.Root variant="success" size="sm">
			<Alert.Title>
				{plural(done.revoked, 'grant')} taken back. The removal is on record.
			</Alert.Title>
		</Alert.Root>
	{/if}

	{#if person === ''}
		<p class="text-muted-foreground m-0">
			Find a person by name or email, or paste their key, to see everything they hold.
		</p>
	{:else if !named}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>
				“{person}” names nobody. Pick someone from the list, or paste their key, like
				<span class="font-mono">dex~08a8684b…</span>
			</Alert.Title>
		</Alert.Root>
	{:else if held === undefined}
		<Spinner label="Reading what they hold…" showLabel />
	{:else if !held.ok}
		<Alert.Root variant="destructive" size="sm">
			<Alert.Title>
				What they hold could not be read: {refusalReason(held.status, held.detail)}.
				<Button variant="secondary" size="xs" onclick={() => void read?.refresh()}>Try again</Button
				>
			</Alert.Title>
		</Alert.Root>
	{:else if objects.length === 0}
		<p class="m-0">{label} holds nothing.</p>
	{:else}
		<div class="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
			<p class="m-0" data-testid="person-summary">
				{label}{person === me ? ' (you)' : ''} holds {summary}, on {plural(
					objects.length,
					'object',
				)}{partial ? ', and more than this page reads' : ''}. A grant on an object holds for
				everything in it.
				<Link class={TEXT_LINK} href={graphHref(storeSubject(person))}>Draw it</Link>
			</p>
			{#if own.length > 0}
				<Button
					variant="secondary"
					size="sm"
					onclick={() => {
						refusal = null;
						open = true;
					}}
				>
					<UserX aria-hidden="true" /> Take all access away
				</Button>
			{/if}
		</div>
		<Table.Root class="text-sm" aria-label="Everything {label} holds">
			<Table.Header>
				<Table.Row class="hover:bg-transparent">
					<Table.Head>Kind</Table.Head>
					<Table.Head>Object</Table.Head>
					<Table.Head>Access level</Table.Head>
					<Table.Head>Through</Table.Head>
					<Table.Head>Since</Table.Head>
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each objects as row (row.object)}
					<!-- One line for each grant, under the object it is on. -->
					{#each row.grants as grant, i (`${grant.tuple.user} ${grant.tuple.relation}`)}
						<Table.Row class="hover:bg-transparent">
							{#if i === 0}
								<Table.Cell
									rowspan={row.grants.length}
									class="text-muted-foreground align-baseline"
								>
									{capitalised(kindWords(row.kind))}
								</Table.Cell>
								<Table.Cell
									rowspan={row.grants.length}
									class="min-w-40 align-baseline whitespace-normal [overflow-wrap:anywhere]"
								>
									{#if row.href}<Link class={TEXT_LINK} href={row.href}>{row.path}</Link
										>{:else}{row.path}{/if}
									{#if row.unnamed}
										<span class="text-muted-foreground block">{row.unnamed}</span>
									{/if}
								</Table.Cell>
							{/if}
							<Table.Cell class="align-baseline whitespace-normal">
								{capitalised(levelOf(grant))}
							</Table.Cell>
							<Table.Cell class="text-muted-foreground align-baseline whitespace-normal">
								{capitalised(throughOf(grant))}
							</Table.Cell>
							<Table.Cell class="text-muted-foreground align-baseline">
								<Since at={grant.tuple.since} />
							</Table.Cell>
						</Table.Row>
					{/each}
				{/each}
			</Table.Body>
		</Table.Root>
	{/if}
</section>

<ConfirmByName
	bind:open
	title="Take all access away from {label}"
	name={label}
	actionLabel="Take all access away"
	{busy}
	error={refusal}
	onconfirm={takeAway}
>
	This takes back {partial ? 'every grant' : plural(own.length, 'grant')} made to
	<span class="font-mono [overflow-wrap:anywhere]">{person}</span>, their places in roles included,
	and records the removal. It cannot be undone here: to give any of it back, someone must grant it
	again.
</ConfirmByName>
