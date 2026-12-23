<script lang="ts">
	// The button that gives someone access to an object, and the dialog behind it. It offers the levels its caller hands
	// it, which are those the reader may give.
	import { UserPlus } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button, buttonVariants } from '@ui-kit/core/button';
	import { Dialog } from '@ui-kit/core/dialog';
	import * as Field from '@ui-kit/core/field';
	import { RadioGroup } from '@ui-kit/core/radio-group';
	import { page } from '$app/state';
	import { mayHaveLanded } from '#lib/api/client.ts';
	import { capitalised } from '#lib/capitalised.ts';
	import { grantAccess } from '#lib/data/remote/access-objects.api.ts';
	import type { GrantKind } from '#lib/data/namespace.ts';
	import PrincipalField from '#lib/people/PrincipalField.svelte';
	import { plural } from '#lib/plural.ts';
	import { roleIdOf } from '#lib/remote/people.api.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import { unlessBusy } from '#lib/unless-busy.ts';
	import { notDone } from './levels.ts';
	import { principalKey } from './principal.ts';
	import { aRung, rungNoun, type Offer } from './rungs.ts';
	import { giveWords, ownName, refusedWords, roleWords } from './way-words.ts';
	import type { AccessFacts, Person } from './ways.ts';

	let {
		kind,
		id,
		project,
		offers,
		people,
		facts,
		ongiven,
	}: {
		kind: GrantKind;
		id: string;
		/** Whose members and roles the person field offers. */
		project: string | null;
		offers: readonly Offer[];
		/** Who can reach the object already, as far as the reader may know. */
		people: readonly Person[];
		facts: AccessFacts;
		/** Called once a grant was or may have been made, with what to say about it; `null` when the dialog says it
		 *  itself. */
		ongiven: (words: string | null) => void;
	} = $props();

	let open = $state(false);
	let who = $state('');
	let level = $state('');
	let every = $state(false);
	let busy = $state(false);
	let problem = $state<string | null>(null);

	const common = $derived(offers.filter((offer) => offer.common));
	const shown = $derived(every || common.length === 0 ? offers : common);
	const chosen = $derived(offers.find((offer) => offer.value === level));

	const key = $derived(principalKey(who.trim()));
	const role = $derived(roleIdOf(key));
	const name = $derived(
		role === null ? principalLabel(key).text : `the role ${roleWords(role, facts.roles)}`,
	);
	/** The same at the start of a sentence, where a person's name or key keeps its own letters. */
	const opening = $derived(role === null ? name : capitalised(name));
	/** Text that names nobody: the catalog takes a key, a typed subject or the people of a role. */
	const noKey = $derived(key !== '' && !/[~:#]/.test(key));

	/** What the grant will change for them. */
	const effect = $derived(
		key === '' || noKey || chosen === undefined
			? null
			: giveWords(chosen.rungs, name, role ? 'role' : people.find((p) => p.key === key), facts),
	);

	function reset(opened: boolean): void {
		if (!opened) return;
		who = '';
		level = '';
		every = false;
		problem = null;
	}

	async function give(): Promise<void> {
		if (busy || chosen === undefined || key === '') return;
		busy = true;
		problem = null;
		// The form can name someone else, and the page show another object, before the first of two grants is answered.
		const asked = { kind, id, user: key };
		const [rungs, named] = [chosen.rungs, opening];
		const given: string[] = [];
		try {
			for (const rung of rungs) {
				// One after the other, because the second level is of no use without the first.
				// oxlint-disable-next-line no-await-in-loop
				const answer = await grantAccess({ ...asked, relation: rung });
				if (!answer.ok) {
					problem = notDone(
						rungNoun(rung),
						'given',
						answer,
						refusedWords(asked.user, page.data.me?.sub ?? '', facts),
					);
					if (given.length > 0)
						problem = `${named} is now ${given.map(aRung).join(' and ')}. ${problem}`;
					if (given.length > 0 || mayHaveLanded(answer)) ongiven(null);
					return;
				}
				given.push(rung);
			}
			open = false;
			ongiven(`${named} is now ${given.map(aRung).join(' and ')} of this ${asked.kind}.`);
		} finally {
			busy = false;
		}
	}
</script>

<Dialog.Root
	bind:open={
		() => open,
		unlessBusy(
			() => busy,
			(next) => (open = next),
		)
	}
	onOpenChange={reset}
>
	<Dialog.Trigger class={buttonVariants({ size: 'sm' })}>
		<UserPlus aria-hidden="true" /> Give access
	</Dialog.Trigger>
	<Dialog.Content class="max-h-[calc(100dvh-2rem)] overflow-y-auto">
		<Dialog.Title class="[overflow-wrap:anywhere]">
			Give access to {kind}
			{ownName({ kind, id })}
		</Dialog.Title>
		<form
			class="flex flex-col gap-5"
			onsubmit={(event) => {
				event.preventDefault();
				void give();
			}}
		>
			<Field.Root label="Person or role">
				{#snippet children({ id: field })}
					<PrincipalField id={field} bind:value={who} label="Person or role" searchable {project} />
				{/snippet}
			</Field.Root>
			<Field.Set class="gap-1">
				<Field.Legend>What they may do</Field.Legend>
				<RadioGroup
					bind:value={level}
					options={shown.map((o) => ({ value: o.value, label: o.label, description: o.does }))}
				/>
				{#if shown.length < offers.length}
					<Button
						type="button"
						variant="ghost"
						size="sm"
						class="self-start"
						onclick={() => (every = true)}
					>
						Show {plural(offers.length - shown.length, 'more level')}
					</Button>
				{/if}
			</Field.Set>
			{#if noKey}
				<Alert.Root variant="warning" size="sm">
					<Alert.Title>
						The catalog knows nobody as “{key}”. Pick someone from the list, or paste their key,
						like
						<span class="font-mono">dex~08a8684b…</span>
					</Alert.Title>
				</Alert.Root>
			{:else if effect}
				<p class="m-0 text-sm" aria-live="polite">{effect}</p>
			{/if}
			{#if problem}
				<Alert.Root live="assertive" variant="destructive" size="sm">
					<Alert.Title>{problem}</Alert.Title>
				</Alert.Root>
			{/if}
			<div class="flex justify-end gap-2">
				<Button type="button" variant="ghost" disabled={busy} onclick={() => (open = false)}>
					Cancel
				</Button>
				<Button type="submit" disabled={busy || chosen === undefined || key === '' || noKey}>
					{busy ? 'Giving access…' : 'Give access'}
				</Button>
			</div>
		</form>
	</Dialog.Content>
</Dialog.Root>
