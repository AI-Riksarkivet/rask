<script lang="ts">
	// Creates a role and puts people in it. Each is a write of its own, so a role can stand with some of them missing: the
	// dialog then keeps those and goes on from there.
	import { X } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { Dialog } from '@ui-kit/core/dialog';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { toast } from '@ui-kit/core/toast';
	import { principalKey } from '#lib/access/principal.ts';
	import {
		assignRole,
		createRole,
		ROLE_DESCRIPTION_MAX,
		roleIdOf,
		type ProjectRole,
	} from '#lib/remote/people.api.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import { unlessBusy } from '#lib/unless-busy.ts';
	import PrincipalField from './PrincipalField.svelte';
	import { refusedInWords, roleRefusedInWords } from './refused.ts';

	let {
		open = $bindable(false),
		project,
		roles,
		searchable,
	}: {
		open?: boolean;
		project: string;
		/** Every role of the project. */
		roles: readonly ProjectRole[];
		/** Whether the catalog answers the reader's searches for people. */
		searchable: boolean;
	} = $props();

	let name = $state('');
	let description = $state('');
	let picked = $state('');
	let people = $state.raw<readonly string[]>([]);
	let busy = $state(false);
	let problem = $state<string | null>(null);
	/** The role this dialog has made, while somebody is still missing from it. */
	let made = $state.raw<ProjectRole | null>(null);

	const taken = $derived(made === null && roles.some((role) => role.name === name.trim()));
	const ready = $derived(name.trim() !== '' && !taken);

	const called = (user: string): string => {
		const nested = roleIdOf(user);
		return nested === null
			? principalLabel(principalKey(user)).text
			: `role ${roles.find((role) => role.id === nested)?.name ?? nested}`;
	};

	function take(): void {
		const user = picked.trim();
		if (user && !people.includes(user)) people = [...people, user];
		picked = '';
	}

	function close(): void {
		open = false;
		name = '';
		description = '';
		picked = '';
		people = [];
		problem = null;
		made = null;
	}

	async function create(): Promise<void> {
		if (busy || !ready) return;
		// Somebody picked and not yet added is meant to be in it.
		take();
		const wanted = name.trim();
		const of = project;
		busy = true;
		problem = null;
		try {
			if (made === null) {
				const res = await createRole({
					project: of,
					name: wanted,
					description: description.trim() || undefined,
				});
				if (!res.ok) {
					problem = refusedInWords(res, `Creating role ${wanted}`);
					return;
				}
				made = res.data;
			}
			const role = made;
			for (const user of people) {
				const res = await assignRole({ project: of, role: role.id, name: role.name, user });
				if (!res.ok) {
					problem = `Role ${role.name} is made. ${roleRefusedInWords(res, `Adding ${called(user)} to it`)}`;
					return;
				}
				people = people.filter((other) => other !== user);
			}
			toast.success(`Created role ${role.name}`);
			close();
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
		<Dialog.Title>New role</Dialog.Title>
		<Dialog.Description>
			A role is granted like a person, and whoever is in it holds what it is granted.
		</Dialog.Description>
		<form
			class="flex flex-col gap-4"
			onsubmit={(e) => {
				e.preventDefault();
				void create();
			}}
		>
			<Field.Root
				label="Role name"
				error={taken ? `This project has a role ${name.trim()} already.` : null}
			>
				{#snippet children(control)}
					<Input
						{...control}
						bind:value={name}
						maxlength={255}
						autocomplete="off"
						disabled={made !== null}
					/>
				{/snippet}
			</Field.Root>
			<Field.Root label="What it is for (optional)">
				{#snippet children(control)}
					<Input
						{...control}
						bind:value={description}
						maxlength={ROLE_DESCRIPTION_MAX}
						disabled={made !== null}
					/>
				{/snippet}
			</Field.Root>
			<Field.Root label="Who is in it (optional)">
				{#snippet children({ id })}
					<div class="flex items-start gap-2">
						<PrincipalField
							{id}
							class="flex-1"
							bind:value={picked}
							label="Who is in it"
							{project}
							{searchable}
						/>
						<Button variant="secondary" disabled={busy || !picked.trim()} onclick={take}>Add</Button
						>
					</div>
					{#if people.length > 0}
						<ul class="m-0 flex list-none flex-wrap gap-1.5 p-0" aria-label="People to add">
							{#each people as user (user)}
								<li class="bg-muted inline-flex items-center gap-1 rounded-md py-0.5 pr-0.5 pl-2">
									<span class="text-sm" title={principalKey(user)}>{called(user)}</span>
									<Button
										variant="ghost"
										size="icon-xs"
										aria-label="Leave out {called(user)}"
										disabled={busy}
										onclick={() => (people = people.filter((other) => other !== user))}
										><X aria-hidden="true" /></Button
									>
								</li>
							{/each}
						</ul>
					{/if}
				{/snippet}
			</Field.Root>
			{#if problem}
				<Alert.Root live="assertive" variant="destructive" size="sm" class="text-sm"
					><Alert.Title>{problem}</Alert.Title></Alert.Root
				>
			{/if}
			<div class="flex justify-end gap-2">
				<Button variant="ghost" type="button" disabled={busy} onclick={close}
					>{made === null ? 'Cancel' : 'Close'}</Button
				>
				<Button type="submit" disabled={busy || !ready}
					>{busy ? 'Creating…' : made === null ? 'Create role' : 'Add the others'}</Button
				>
			</div>
		</form>
	</Dialog.Content>
</Dialog.Root>
