<script lang="ts">
	// The button that gives someone a level on the node opened, and the dialog behind it, which writes the grant to the
	// store as it is, for a time where the model lets the level have one.
	import { Plus } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button, buttonVariants } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import { Dialog } from '@ui-kit/core/dialog';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { Select } from '@ui-kit/core/select';
	import PrincipalField from '#lib/people/PrincipalField.svelte';
	import { principalWords } from '#lib/remote/principal-names.svelte.ts';
	import { unlessBusy } from '#lib/unless-busy.ts';
	import { writeTuple } from '../remote/access.api';
	import GrantEffect from './GrantEffect.svelte';
	import { ADMINS_ONLY, notDone } from './levels.ts';
	import { principalKey } from './principal.ts';
	import { rungLabel, rungNoun } from './rungs.ts';
	import type { ModelConditions } from './time-box.ts';

	type Props = {
		/** The object as the store names it: a table or a namespace by its uuid. */
		object: string;
		/** What the catalog calls a table or a namespace. */
		catalogName: string | null;
		/** The object in words. */
		where: string;
		/** The levels that can be granted on it, each with the conditions that such a grant may carry. */
		levels: readonly { name: string; conditions: readonly string[] }[];
		/** The parameters of each condition of the model. */
		conditions: ModelConditions;
		/** Called once a grant was written, with what to say of it. */
		ondone: (message: { ok: true; text: string }) => void;
	};

	let { object, catalogName, where, levels, conditions, ondone }: Props = $props();

	const uid = $props.id();
	/** Someone is added to a role, and is given access to anything else. */
	const act = $derived(object.startsWith('role:') ? 'Add someone' : 'Give access');

	let open = $state(false);
	let busy = $state(false);
	let problem = $state<string | null>(null);
	let gUser = $state('');
	let gRelation = $state('');
	/** Whether the grant ends by itself. */
	let timed = $state(false);
	/** Parameter values, keyed by name. */
	let gParams = $state<Record<string, string>>({});

	const offered = $derived(levels.find((l) => l.name === gRelation)?.conditions ?? []);
	const gCondition = $derived(timed ? (offered[0] ?? '') : '');

	/** The parameters the grant must carry. Each check supplies `current_time`; written into the grant it would
	 *  stop the clock and the grant would never expire. */
	const conditionParams = $derived(
		Object.entries(conditions[gCondition] ?? {}).filter(([name]) => name !== 'current_time'),
	);

	/** Go durations, the form the condition's `duration` takes. */
	const DURATION_PRESETS = ['1h', '4h', '8h', '24h', '72h', '168h'];

	/** Whether every parameter is given; `grant` fills a blank `timestamp` with the moment of writing. */
	const conditionReady = $derived(
		!gCondition ||
			conditionParams.every(
				([name, type]) => type === 'timestamp' || (gParams[name] ?? '').trim().length > 0,
			),
	);

	async function grant(): Promise<void> {
		const t = {
			user: gUser.trim(),
			relation: gRelation.trim(),
			object,
			name: catalogName,
			...(gCondition
				? {
						condition: {
							name: gCondition,
							context: Object.fromEntries(
								conditionParams.map(([name, type]) => [
									name,
									(gParams[name] ?? '').trim() ||
										(type === 'timestamp' ? new Date().toISOString() : ''),
								]),
							),
						},
					}
				: {}),
		};
		// The form also submits on Enter, so the button's guard is repeated here.
		if (busy || !conditionReady || !t.user || !t.relation) return;
		busy = true;
		problem = null;
		try {
			const res = await writeTuple(t);
			if (!res.ok) {
				problem = notDone(rungNoun(t.relation), 'given', res, ADMINS_ONLY);
				return;
			}
			open = false;
			ondone({
				ok: true,
				text: `Given: ${rungNoun(t.relation)} on ${where}, to ${principalWords(principalKey(t.user))}.`,
			});
		} finally {
			busy = false;
		}
	}

	function reset(opened: boolean): void {
		if (!opened) return;
		gUser = gRelation = '';
		timed = false;
		gParams = {};
		problem = null;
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
	<Dialog.Trigger class={buttonVariants({ size: 'xs', variant: 'secondary' })}>
		<Plus aria-hidden="true" />
		{act}
	</Dialog.Trigger>
	<Dialog.Content class="max-h-[calc(100dvh-2rem)] overflow-y-auto">
		<Dialog.Title class="[overflow-wrap:anywhere]">{act} to {where}</Dialog.Title>
		<form
			class="flex flex-col gap-4"
			onsubmit={(e) => {
				e.preventDefault();
				void grant();
			}}
		>
			<Field.Root label="Person or role">
				{#snippet children({ id })}
					<PrincipalField {id} bind:value={gUser} label="Person or role" searchable />
				{/snippet}
			</Field.Root>
			<Field.Root label="Access level">
				{#snippet children({ id })}
					<Select
						{id}
						bind:value={gRelation}
						ariaLabel="Access level"
						placeholder="Pick a level"
						options={levels.map(({ name }) => ({ value: name, label: rungLabel(name) }))}
					/>
				{/snippet}
			</Field.Root>
			{#if offered.length > 0}
				<div class="flex flex-col gap-2">
					<!-- Do not wrap the checkbox in the <label>: it is a <button>, and the label would send
					     each click to it a second time. -->
					<div class="flex items-center gap-2 text-sm">
						<Checkbox
							id="{uid}-timed"
							checked={timed}
							aria-label="End it by itself"
							onCheckedChange={(checked) => {
								timed = checked === true;
								gParams = {};
							}}
						/>
						<label for="{uid}-timed">End it by itself</label>
					</div>
					{#if timed}
						{#each conditionParams as [name, type] (name)}
							{#if type === 'duration'}
								<div class="flex flex-col gap-1" role="group" aria-label="How long it lasts">
									<span class="text-xs font-medium">How long it lasts</span>
									<div class="flex flex-wrap gap-1">
										{#each DURATION_PRESETS as preset (preset)}
											<Button
												size="sm"
												variant="outline"
												aria-pressed={gParams[name] === preset}
												onclick={() => {
													gParams = { ...gParams, [name]: preset };
												}}
											>
												{preset}
											</Button>
										{/each}
									</div>
								</div>
							{:else if type !== 'timestamp'}
								<Field.Root label="{name} ({type})">
									{#snippet children(control)}
										<Input
											{...control}
											value={gParams[name] ?? ''}
											class="font-mono text-sm"
											oninput={(e) => {
												gParams = { ...gParams, [name]: e.currentTarget.value };
											}}
										/>
									{/snippet}
								</Field.Root>
							{/if}
						{/each}
					{/if}
				</div>
			{/if}
			<!-- Any edit drops the answer, which was about the grant as it was. -->
			{#key JSON.stringify([object, gUser, gRelation, gCondition, gParams])}
				<GrantEffect user={gUser} relation={gRelation} {object} ready={conditionReady} />
			{/key}
			{#if problem}
				<Alert.Root live="assertive" variant="destructive" size="sm">
					<Alert.Title>{problem}</Alert.Title>
				</Alert.Root>
			{/if}
			<div class="flex justify-end gap-2">
				<Button variant="ghost" type="button" disabled={busy} onclick={() => (open = false)}>
					Cancel
				</Button>
				<Button
					type="submit"
					disabled={busy || !conditionReady || !gUser.trim() || !gRelation.trim()}
				>
					{busy ? 'Giving…' : act}
				</Button>
			</div>
		</form>
	</Dialog.Content>
</Dialog.Root>
