<script lang="ts">
	// An object's Access page: who can reach it, what each of them can do and through which grant, and the controls that
	// give access and take it back. Mount it afresh for each object, because it holds what the reader opened.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { Spinner } from '@ui-kit/core/spinner';
	import { capitalised } from '#lib/capitalised.ts';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import type { GrantKind } from '#lib/data/namespace.ts';
	import { revokeAccess } from '#lib/data/remote/access-objects.api.ts';
	import Fold from '#lib/Fold.svelte';
	import { roleIdOf } from '#lib/remote/people.api.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import GiveAccess from './GiveAccess.svelte';
	import GrantsInside from './GrantsInside.svelte';
	import { levelName, notDone, refusalReason } from './levels.ts';
	import PeopleWithAccess from './PeopleWithAccess.svelte';
	import { fetchReach, type Reach } from './reach.api.ts';
	import { aRung, OFFERS, rungNoun } from './rungs.ts';
	import StoredGrants from './StoredGrants.svelte';
	import { doInWords, managedWords, roleWords, takeBackWords } from './way-words.ts';
	import { peopleOf, POWERS, told, type AccessFacts, type StoredGrant } from './ways.ts';

	let { kind, id }: { kind: GrantKind; id: string } = $props();

	const read = $derived(fetchReach({ kind, id }));
	const reach = $derived(read.current);
	const people = $derived(
		reach?.holders.ok ? peopleOf(kind, reach.holders.data, reach.facts, Date.now()) : [],
	);
	const permissions = $derived(reach?.mine.ok ? reach.mine.data : null);
	const offers = $derived(
		OFFERS[kind].filter((offer) =>
			offer.rungs.every((rung) => permissions?.[`can_grant_${rung}`] === true),
		),
	);
	const mayTakeBack = $derived(permissions?.['can_revoke_grant'] === true);

	/** Who sees the whole list, by the right the catalog asks for it. */
	const LISTED_TO: Readonly<Record<GrantKind, string>> = {
		table: 'its owners and grant managers',
		namespace: 'its owners and grant managers',
		warehouse: 'its grant managers',
		project: 'its security admins',
	};
	/** What the reader can do, where the list of everyone is not theirs to see. */
	const own = $derived.by((): string => {
		if (permissions === null) return '';
		const says = told(kind, (action) => permissions[action], Object.keys(permissions));
		const can = POWERS.filter((p) => says[p] === true);
		return can.length === 0 ? '' : `You can ${doInWords(can, `this ${kind}`)}. `;
	});
	const refused = (holders: Reach['holders']): boolean =>
		!holders.ok && (holders.status === 403 || holders.status === 404);

	const managed = $derived(reach === undefined ? null : managedWords(reach.facts));

	/** What could not be read, a line for each reason. */
	const gaps = $derived.by((): string[] => {
		const by = new Map<string, string[]>();
		for (const { what, why } of reach?.unread ?? []) by.set(why, [...(by.get(why) ?? []), what]);
		return [
			...(reach?.truncated
				? [
						'The catalog cut its list short, so a person above, or what they can do, may be missing.',
					]
				: []),
			...[...by].map(
				([why, what]) =>
					`${capitalised(why)}: ${what.join(', ')}. So a reason above may be missing.`,
			),
		];
	});

	let outcome = $state<{ ok: boolean; text: string } | null>(null);
	let leaving = $state.raw<StoredGrant | null>(null);
	let busy = $state(false);

	const nameOf = (grant: StoredGrant, facts: AccessFacts): string => {
		const role = roleIdOf(grant.subject);
		return role === null
			? principalLabel(grant.subject).text
			: `the role ${roleWords(role, facts.roles)}`;
	};

	async function takeBack(grant: StoredGrant): Promise<void> {
		if (busy || reach === undefined) return;
		busy = true;
		outcome = null;
		const name = nameOf(grant, reach.facts);
		const opening = roleIdOf(grant.subject) === null ? name : capitalised(name);
		try {
			const answer = await revokeAccess({
				kind,
				id,
				user: grant.subject,
				relation: grant.rung,
			});
			if (answer.ok)
				outcome = {
					ok: true,
					text: `${opening} is no longer ${aRung(grant.rung)} of this ${kind}.`,
				};
			else {
				const refused = `you may no longer take back access on this ${kind}`;
				outcome = {
					ok: false,
					text: notDone(rungNoun(grant.rung), 'taken back', answer, refused),
				};
			}
			await read.refresh();
		} finally {
			busy = false;
		}
	}
</script>

{#snippet give()}
	{#if reach && offers.length > 0}
		<GiveAccess
			{kind}
			{id}
			project={reach.project}
			{offers}
			{people}
			facts={reach.facts}
			ongiven={(words) => {
				outcome = words === null ? null : { ok: true, text: words };
				void read.refresh();
			}}
		/>
	{/if}
{/snippet}

<div class="flex flex-col gap-3 text-sm" data-testid="access-grants">
	{#if reach === undefined}
		<Spinner label="Reading who can reach this {kind}…" showLabel />
	{:else}
		{#if outcome}
			<Alert.Root
				live={outcome.ok ? 'polite' : 'assertive'}
				variant={outcome.ok ? 'success' : 'destructive'}
				size="sm"
				data-testid="access-outcome"
			>
				<Alert.Title>{outcome.text}</Alert.Title>
			</Alert.Root>
		{/if}
		{#if reach.holders.ok}
			<PeopleWithAccess
				{kind}
				{people}
				{reach}
				ontakeback={mayTakeBack ? (grant) => (leaving = grant) : null}
				action={give}
			/>
			{#each gaps as gap (gap)}
				<p class="text-muted-foreground m-0">{gap}</p>
			{/each}
		{:else}
			<div class="flex flex-wrap items-center justify-between gap-3">
				{#if refused(reach.holders)}
					<p class="m-0">{own}Who can reach it is for {LISTED_TO[kind]} to see.</p>
				{:else}
					<p class="m-0">
						Who can reach this {kind} could not be read: {refusalReason(
							reach.holders.status,
							reach.holders.detail,
						)}.
						{#if reach.holders.status !== 406}
							<Button variant="secondary" size="xs" onclick={() => void read.refresh()}>
								Try again
							</Button>
						{/if}
					</p>
				{/if}
				{@render give()}
			</div>
		{/if}
		{#if managed !== null}<p class="text-muted-foreground m-0">{managed}</p>{/if}
		{#if !reach.mine.ok && reach.mine.status !== 406}
			<p class="text-muted-foreground m-0" data-testid="access-rights-unread">
				What you may change here could not be read: {refusalReason(
					reach.mine.status,
					reach.mine.detail,
				)}.
			</p>
		{:else if reach.mine.ok && offers.length === 0 && !mayTakeBack}
			<p class="text-muted-foreground m-0" data-testid="access-no-change">
				You cannot change who can reach this {kind}: {kind === 'project'
					? 'its admins and security admins'
					: 'its grant managers'} can.
			</p>
		{/if}
		{#if reach.facts.grants.length > 0 || reach.holders.ok}
			{#if kind === 'warehouse' || kind === 'namespace'}
				<Fold label="Access to what is in it">
					<GrantsInside
						{kind}
						{id}
						{mayTakeBack}
						project={reach.project}
						known={reach.facts.roles}
					/>
				</Fold>
			{/if}
			<Fold label="As the catalog stores it: every grant, and who may do each action">
				<StoredGrants
					{kind}
					{reach}
					ontakeback={mayTakeBack ? (grant) => (leaving = grant) : null}
				/>
			</Fold>
		{/if}
	{/if}
</div>

<ConfirmWrite
	bind:about={leaving}
	title={(grant) =>
		`Take back ${rungNoun(grant.rung)} on ${kind} ${levelName({ kind, id })} from ${reach ? nameOf(grant, reach.facts) : grant.subject}?`}
	actionLabel={() => 'Take back'}
	{busy}
	onconfirm={takeBack}
>
	{#snippet children(grant)}
		{#if reach}
			{takeBackWords(
				grant,
				people.find((person) => person.key === grant.subject),
				reach.facts,
				Date.now(),
				reach.unread.length > 0,
			)}
		{/if}
	{/snippet}
</ConfirmWrite>
