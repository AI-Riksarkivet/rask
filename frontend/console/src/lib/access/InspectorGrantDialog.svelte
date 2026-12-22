<script lang="ts">
	// Writes one tuple to the live store, optionally time-boxed by a condition of the model.
	import { Button } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import { Dialog } from '@ui-kit/core/dialog';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { Select } from '@ui-kit/core/select';
	import { namedObject } from '../access';
	import { writeTuple } from '../remote/access.api';
	import GrantEffect from './GrantEffect.svelte';

	type Props = {
		open: boolean;
		/** The object's id in the store: a table or a namespace by its uuid. */
		selected: string | null;
		/** The table's or namespace's current name. */
		selectedName: string | null;
		/** The relations a tuple on this object's type may name; the catalog refuses any other. */
		assignableRelations: readonly string[];
		/** The signed-in person's principal key. */
		mySub: string | null;
		/** `{condition: {parameter: type}}` from the model. */
		modelConditions: Record<string, Record<string, string>>;
		/** Called with the write's outcome, after the dialog closed when it succeeded. */
		ondone: (message: { ok: boolean; text: string }) => Promise<void>;
	};

	let {
		open = $bindable(false),
		selected,
		selectedName,
		assignableRelations,
		mySub,
		modelConditions,
		ondone,
	}: Props = $props();

	const uid = $props.id();

	let busy = $state(false);
	let gUser = $state('');
	let gRelation = $state('');
	/** The condition to attach, '' for a permanent grant. */
	let gCondition = $state('');
	/** Parameter values, keyed by name. */
	let gParams = $state<Record<string, string>>({});

	const conditionChoices = $derived(Object.keys(modelConditions));

	/** The parameters the grant must carry. Each check supplies `current_time`; written into the grant it would
	 *  stop the clock and the grant would never expire. */
	const conditionParams = $derived(
		Object.entries(modelConditions[gCondition] ?? {}).filter(([name]) => name !== 'current_time'),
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
			object: selected ?? '',
			name: selectedName,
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
		if (busy || !conditionReady || !t.user || !t.relation || !t.object) return;
		busy = true;
		try {
			const res = await writeTuple(t);
			if (res.ok) {
				open = false;
				gUser = gRelation = gCondition = '';
				gParams = {};
			}
			await ondone(
				res.ok
					? {
							ok: true,
							text: `Wrote (${t.user}, ${t.relation}, ${namedObject(t.object, t.name)}).`,
						}
					: { ok: false, text: res.status === 403 ? 'Denied: estate-admin only.' : res.detail },
			);
		} finally {
			busy = false;
		}
	}
</script>

<Dialog.Root bind:open>
	<Dialog.Content>
		<Dialog.Title>Grant on {selected}</Dialog.Title>
		<Dialog.Description>
			Writes one grant to the live store. Only a permission granted directly is accepted — a derived
			<span class="font-mono">can_*</span> is rejected by the catalog.
		</Dialog.Description>
		<form
			class="flex flex-col gap-2"
			onsubmit={(e) => {
				e.preventDefault();
				grant();
			}}
		>
			<Field.Root
				label="Grant to"
				description="A principal, <idp-id>~<user id>, not a username. Or a userset: role:<id>#assignee."
			>
				{#snippet children(control)}
					<div class="flex items-center gap-2">
						<Input
							{...control}
							bind:value={gUser}
							class="flex-1 font-mono text-[0.8125rem]"
							placeholder="dex~08a8684b…"
						/>
						{#if mySub}
							<Button
								size="sm"
								variant="ghost"
								type="button"
								onclick={() => {
									gUser = mySub ?? '';
								}}
							>
								use my identity
							</Button>
						{/if}
					</div>
				{/snippet}
			</Field.Root>

			<div class="flex flex-col gap-1.5">
				{#if assignableRelations.length}
					<!-- A Select takes no id, so it is named by its `ariaLabel`. -->
					<span class="text-xs" aria-hidden="true">Permission to grant</span>
					<Select
						bind:value={gRelation}
						ariaLabel="Permission to grant"
						placeholder="choose a permission…"
						options={assignableRelations.map((r) => ({ value: r, label: r }))}
					/>
					<p class="text-muted-foreground text-[0.8125rem]">
						Only the permissions granted directly on
						<span class="font-mono">{selected?.split(':')[0]}</span>. A derived
						<span class="font-mono">can_*</span> is computed by the model and cannot be granted.
					</p>

					{#if conditionChoices.length}
						<div class="border-border flex flex-col gap-1 rounded-md border p-2">
							<!-- Do not wrap the checkbox in the <label>: it is a <button>, and the label would send
							     each click to it a second time. -->
							<div class="flex items-center gap-2 text-[0.8125rem]">
								<Checkbox
									id="{uid}-time-box"
									checked={gCondition !== ''}
									aria-label="Time-box this grant"
									onCheckedChange={(checked) => {
										gCondition = checked ? (conditionChoices[0] ?? '') : '';
										gParams = {};
									}}
								/>
								<label for="{uid}-time-box">Time-box this grant</label>
							</div>

							{#if gCondition}
								<p class="text-muted-foreground text-[0.8125rem]">
									Expires by itself — nobody has to remember to revoke it. Evaluated by
									<span class="font-mono">{gCondition}</span> at every check.
								</p>
								{#each conditionParams as [name, type] (name)}
									{#if type === 'duration'}
										<div class="flex flex-col gap-1 pt-1" role="group" aria-label={name}>
											<span class="text-xs">
												{name} <span class="text-muted-foreground">({type})</span>
											</span>
											<div class="flex flex-wrap gap-1">
												{#each DURATION_PRESETS as preset (preset)}
													<Button
														size="sm"
														variant={gParams[name] === preset ? 'default' : 'outline'}
														onclick={() => {
															gParams = { ...gParams, [name]: preset };
														}}
													>
														{preset}
													</Button>
												{/each}
											</div>
										</div>
									{:else}
										<Field.Root
											label="Condition parameter {name} ({type})"
											description={type === 'timestamp'
												? 'Blank means now: the window opens when you grant.'
												: undefined}
											class="pt-1"
										>
											{#snippet children(control)}
												<Input
													{...control}
													value={gParams[name] ?? ''}
													class="font-mono text-[0.8125rem]"
													placeholder={type === 'timestamp' ? 'now' : type}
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
				{:else}
					<Field.Root label="Permission to grant">
						{#snippet children(control)}
							<Input
								{...control}
								bind:value={gRelation}
								class="font-mono text-[0.8125rem]"
								placeholder="reader"
							/>
						{/snippet}
					</Field.Root>
				{/if}
			</div>
			<!-- Any edit drops a simulated answer, which was about the grant as it was. -->
			{#key JSON.stringify([selected, gUser, gRelation, gCondition, gParams])}
				<GrantEffect user={gUser} relation={gRelation} object={selected} ready={conditionReady} />
			{/key}

			<div class="mt-1 flex justify-end gap-2">
				<Button variant="outline" type="button" disabled={busy} onclick={() => (open = false)}>
					Cancel
				</Button>
				<Button
					type="submit"
					disabled={busy || !conditionReady || !gUser.trim() || !gRelation.trim()}
				>
					{busy ? '…' : 'Write tuple'}
				</Button>
			</div>
		</form>
	</Dialog.Content>
</Dialog.Root>
