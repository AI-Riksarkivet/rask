<script lang="ts">
	// Creates a warehouse in a project. A refusal stays in the dialog, with what was typed.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import { Dialog } from '@ui-kit/core/dialog';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { Select } from '@ui-kit/core/select';
	import { toast } from '@ui-kit/core/toast';
	import { page } from '$app/state';
	import { isEstateAdmin } from '#lib/estate-admin.ts';
	import { unlessBusy } from '#lib/unless-busy.ts';
	import { writeFailed } from '#lib/write-failed.ts';
	import { createWarehouse } from './remote/warehouses.api.ts';

	let {
		open = $bindable(false),
		project,
		taken,
	}: {
		open?: boolean;
		project: string;
		/** The warehouses the reader can see, of every project: the catalog has one of a name. */
		taken: readonly string[];
	} = $props();

	/** A warehouse's id and a bucket's name, as the catalog takes them. */
	const NAME = /^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$/;
	const RULE = '3 to 63 lower-case letters, digits and hyphens, with no hyphen at either end.';
	/** The most days the catalog keeps what is dropped. */
	const MOST_DAYS = 365;

	const EMPTY = { id: '', bucket: '', adopt: false, keep: 'estate', days: '7' };
	let draft = $state({ ...EMPTY });
	/** Whether the field was left, since a name that is still being typed is too short and no mistake yet. */
	let left = $state({ id: false, bucket: false });
	let busy = $state(false);
	let problem = $state<string | null>(null);

	const id = $derived(draft.id.trim());
	const bucket = $derived(draft.bucket.trim());
	const wrong = (name: string, finished: boolean): string | null =>
		name === '' || NAME.test(name) || (!finished && /^[a-z0-9][a-z0-9-]{0,62}$/.test(name))
			? null
			: 'The catalog takes no such name.';
	const idError = $derived(
		taken.includes(id) ? `There is a warehouse ${id} already.` : wrong(id, left.id),
	);
	const bucketError = $derived(wrong(bucket, left.bucket));
	/** What a drop in it does; `null` where the days are no number the catalog takes. */
	const profile = $derived.by(() => {
		if (draft.keep !== 'soft') return { mode: draft.keep === 'hard' ? 'hard' : 'estate' } as const;
		const days = Number(draft.days);
		return days > 0 && days <= MOST_DAYS ? ({ mode: 'soft', grace_days: days } as const) : null;
	});
	const ready = $derived(
		NAME.test(id) &&
			!taken.includes(id) &&
			(bucket === '' || NAME.test(bucket)) &&
			profile !== null,
	);

	/** The catalog gives a project a bucket that stands only on the word of an admin of the estate. */
	const mayAdopt = $derived(isEstateAdmin(page.data.me));

	function close(): void {
		open = false;
		draft = { ...EMPTY };
		left = { id: false, bucket: false };
		problem = null;
	}

	async function create(): Promise<void> {
		if (busy || !ready || profile === null) return;
		const wanted = {
			id,
			project,
			bucket: bucket || null,
			...(mayAdopt && draft.adopt ? { adopt_bucket: true } : {}),
			...(profile.mode === 'estate' ? {} : { delete_profile: profile }),
		};
		busy = true;
		problem = null;
		try {
			const res = await createWarehouse(wanted);
			if (res.ok) {
				toast.success(`Created the warehouse ${res.data.id}`, {
					description: `Its bucket is ${res.data.bucket}.`,
				});
				close();
			} else
				problem = writeFailed(
					// The catalog answers a refused create 404, so that it does not tell whether the project exists.
					res.status === 404 ? { ...res, status: 403 } : res,
					{
						act: 'create a warehouse in this project',
						maybe: 'it may have been created',
						rule: 'only an admin of the project may',
						repeatable: true,
					},
				);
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
			(next) => {
				if (!next) close();
			},
		)
	}
>
	<Dialog.Content>
		<Dialog.Title>New warehouse</Dialog.Title>
		<Dialog.Description>
			A warehouse keeps its namespaces and tables in one bucket. You become its owner.
		</Dialog.Description>
		<form
			class="flex flex-col gap-4"
			onsubmit={(e) => {
				e.preventDefault();
				void create();
			}}
		>
			<Field.Root label="Name" description={RULE} error={idError}>
				{#snippet children(control)}
					<Input
						{...control}
						bind:value={draft.id}
						autocomplete="off"
						spellcheck={false}
						onblur={() => (left.id = true)}
					/>
				{/snippet}
			</Field.Root>
			<Field.Root
				label="Bucket"
				description="The catalog makes it. Left empty, it has the warehouse’s name."
				error={bucketError}
			>
				{#snippet children(control)}
					<Input
						{...control}
						bind:value={draft.bucket}
						autocomplete="off"
						spellcheck={false}
						onblur={() => (left.bucket = true)}
					/>
				{/snippet}
			</Field.Root>
			{#if mayAdopt}
				<label class="flex items-start gap-2 text-sm">
					<Checkbox class="mt-0.5" bind:checked={draft.adopt} />
					<span
						>Adopt a bucket that exists
						<span class="text-muted-foreground block"
							>This project then holds whatever is in it. One that belongs to another warehouse is
							refused.</span
						>
					</span>
				</label>
			{/if}
			<div class="flex flex-wrap items-start gap-3">
				<Field.Root label="What is dropped in it">
					{#snippet children({ id: field })}
						<Select
							id={field}
							bind:value={draft.keep}
							ariaLabel="What is dropped in it"
							options={[
								{ value: 'estate', label: 'Is kept as the estate’s default says' },
								{ value: 'soft', label: 'Is kept for some days' },
								{ value: 'hard', label: 'Is deleted at once' },
							]}
						/>
					{/snippet}
				</Field.Root>
				{#if draft.keep === 'soft'}
					<Field.Root
						label="Days"
						class="w-40"
						error={profile === null && draft.days !== ''
							? `More than 0, at most ${MOST_DAYS}.`
							: null}
					>
						{#snippet children(control)}
							<Input {...control} inputmode="decimal" bind:value={draft.days} />
						{/snippet}
					</Field.Root>
				{/if}
			</div>
			{#if problem}
				<Alert.Root live="assertive" variant="destructive" size="sm" class="text-sm"
					><Alert.Title>{problem}</Alert.Title></Alert.Root
				>
			{/if}
			<div class="flex justify-end gap-2">
				<Button variant="ghost" type="button" disabled={busy} onclick={close}>Cancel</Button>
				<Button type="submit" disabled={busy || !ready}
					>{busy ? 'Creating…' : 'Create warehouse'}</Button
				>
			</div>
		</form>
	</Dialog.Content>
</Dialog.Root>
