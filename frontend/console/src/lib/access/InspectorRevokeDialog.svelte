<script lang="ts">
	// Asks before one stored grant is taken back, and says how many hold the level on the object now.
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import { plural } from '#lib/plural.ts';
	import { principalWords } from '#lib/remote/principal-names.svelte.ts';
	import type { Tuple } from '../access';
	import { deleteTuple, listUsers } from '../remote/access.api';
	import { namedObject } from '../access';
	import { objectWords } from './asked-words.ts';
	import HolderName from './HolderName.svelte';
	import { ADMINS_ONLY, notDone } from './levels.ts';
	import { principalKey } from './principal.ts';
	import { rungNoun } from './rungs.ts';

	type Props = {
		/** The grant to take back; `null` keeps the question closed. */
		target: Tuple | null;
		onclose: () => void;
		/** Called with the write's outcome. */
		ondone: (message: { ok: boolean; text: string }) => void;
	};

	let { target, onclose, ondone }: Props = $props();

	let busy = $state(false);

	const what = ({ relation, object, name }: Tuple): string =>
		`${rungNoun(relation)} on ${objectWords(namedObject(object, name))}`;

	async function takeBack(grant: Tuple): Promise<void> {
		if (busy) return;
		busy = true;
		try {
			const answer = await deleteTuple(grant);
			ondone(
				answer.ok
					? {
							ok: true,
							text: `Taken back: ${what(grant)}, from ${principalWords(principalKey(grant.user))}.`,
						}
					: {
							ok: false,
							text: notDone(rungNoun(grant.relation), 'taken back', answer, ADMINS_ONLY),
						},
			);
		} finally {
			busy = false;
		}
	}
</script>

<ConfirmWrite
	bind:about={
		() => target,
		(next) => {
			if (next === null) onclose();
		}
	}
	title={(grant) => `Take back ${what(grant)}?`}
	actionLabel={() => 'Take back'}
	{busy}
	onconfirm={takeBack}
>
	{#snippet children(grant)}
		{@const holders = listUsers({ object: grant.object, relation: grant.relation })}
		<HolderName user={grant.user} /> loses what this grant gives. What another grant, a role or a level
		above gives them stays.
		<span class="mt-2 block">
			{#if holders.current === undefined}
				Counting who holds it here…
			{:else if holders.current.ok}
				{@const { users, truncated } = holders.current.data}
				{truncated ? 'At least ' : ''}{plural(
					users.length,
					'person or account',
					'people and accounts',
				)}
				{users.length === 1 ? 'holds' : 'hold'} it here now.
			{:else}
				Who else holds it here could not be counted.
			{/if}
		</span>
		<span class="mt-2 block font-mono text-xs [overflow-wrap:anywhere]"
			>({grant.user}, {grant.relation}, {grant.object})</span
		>
	{/snippet}
</ConfirmWrite>
