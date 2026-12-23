<script lang="ts">
	// Asks before one stored grant is revoked, and says how many principals hold the relation on the object now.
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import type { Tuple } from '../access';
	import { deleteTuple, fetchRoleName, listUsers } from '../remote/access.api';
	import { roleIdOf } from '../remote/people.api.ts';
	import { Subject } from './identity/index.ts';

	type Props = {
		/** The tuple to revoke; `null` keeps the question closed. */
		target: Tuple | null;
		onclose: () => void;
		/** Called with the write's outcome; the question closes once it resolves. */
		ondone: (message: { ok: boolean; text: string }) => Promise<void>;
	};

	let { target, onclose, ondone }: Props = $props();

	let busy = $state(false);

	const objectInWords = ({ object, name }: Tuple): string => {
		const colon = object.indexOf(':');
		return `${object.slice(0, colon)} ${name ? catalogPath(name) : object.slice(colon + 1)}`;
	};

	async function revoke(t: Tuple): Promise<void> {
		if (busy) return;
		busy = true;
		try {
			const res = await deleteTuple(t);
			await ondone(
				res.ok
					? { ok: true, text: `Revoked (${t.user}, ${t.relation}, ${t.object}).` }
					: { ok: false, text: res.detail },
			);
		} finally {
			busy = false;
		}
	}
</script>

{#snippet holder(user: string)}
	{@const role = roleIdOf(user)}
	{#if role === null}
		<Subject value={user} />
	{:else}
		{@const read = fetchRoleName(role)}
		Everyone in role {read.current?.ok ? read.current.name : role}
	{/if}
{/snippet}

<ConfirmWrite
	bind:about={
		() => target,
		(next) => {
			if (next === null) onclose();
		}
	}
	title={(t) => `Revoke ${t.relation} on ${objectInWords(t)}?`}
	actionLabel={() => 'Revoke'}
	{busy}
	onconfirm={revoke}
>
	{#snippet children(t)}
		{@const holders = listUsers({ object: t.object, relation: t.relation })}
		{@render holder(t.user)} loses what this grant gives. What another grant, a role or a level above gives
		them stays.
		<span class="mt-2 block">
			{#if holders.current === undefined}
				Counting who holds it here…
			{:else if holders.current.ok}
				{@const { users, truncated } = holders.current.data}
				{users.length === 1
					? '1 principal currently holds'
					: `${users.length} principals currently hold`}
				<span class="font-mono">{t.relation}</span> here.
				{#if truncated}The list may be incomplete, so there may be more.{/if}
			{:else}
				Who else holds it here could not be counted.
			{/if}
		</span>
		<span class="mt-2 block font-mono text-xs [overflow-wrap:anywhere]"
			>({t.user}, {t.relation}, {t.object})</span
		>
	{/snippet}
</ConfirmWrite>
