<script lang="ts">
	// Who owns a role, with controls to add and take away an owner. An owner is a person, never another role.
	import { Trash2 } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import { Subject } from '#lib/access/identity/index.ts';
	import { principalKey } from '#lib/access/principal.ts';
	import Since from '#lib/access/Since.svelte';
	import {
		addRoleOwner,
		removeRoleOwner,
		type ProjectRole,
		type RoleHolder,
	} from '#lib/remote/people.api.ts';
	import PrincipalField from './PrincipalField.svelte';
	import { refusedInWords } from './refused.ts';

	let {
		project,
		role,
		owners,
		writable,
	}: {
		project: string;
		role: ProjectRole;
		owners: readonly RoleHolder[];
		/** Whether to show the controls. */
		writable: boolean;
	} = $props();

	let typed = $state('');
	let busy = $state(false);
	let message = $state<{ ok: boolean; text: string } | null>(null);

	async function change(
		write: typeof addRoleOwner,
		user: string,
		done: string,
		what: string,
	): Promise<void> {
		if (busy || !user) return;
		busy = true;
		message = null;
		try {
			const res = await write({ project, role: role.id, name: role.name, user });
			if (res.ok) {
				typed = '';
				message = { ok: true, text: done };
			} else message = { ok: false, text: refusedInWords(res.status, res.detail, what) };
		} finally {
			busy = false;
		}
	}

	/** Whose ownership is asked about. */
	let leaving = $state<string | null>(null);

	const add = (): Promise<void> =>
		change(
			addRoleOwner,
			typed.trim(),
			`Added an owner of role ${role.name}.`,
			`Adding an owner of role ${role.name}`,
		);
	const remove = (user: string): Promise<void> =>
		change(
			removeRoleOwner,
			user,
			`Removed an owner of role ${role.name}.`,
			`Removing an owner of role ${role.name}`,
		);
</script>

<section
	class="flex flex-col gap-2"
	aria-label={`Owners of role ${role.name}`}
	data-testid="role-owners"
>
	<h2 class="text-muted-foreground m-0 text-[0.6875rem] tracking-[0.05em] uppercase">Owners</h2>
	{#if owners.length === 0}
		<p class="text-muted-foreground">No one owns this role.</p>
	{:else}
		<ul class="m-0 flex list-none flex-col gap-1 p-0">
			{#each owners as { user, since } (user)}
				<li class="flex flex-wrap items-center gap-2 text-[0.8125rem]" data-testid="role-owner">
					<Subject value={user} />
					<span class="text-muted-foreground">since <Since at={since} /></span>
					{#if writable}
						<Button
							variant="ghost"
							size="xs"
							class="text-muted-foreground hover:text-destructive"
							disabled={busy}
							aria-label={`Remove ${principalKey(user)} as owner of role ${role.name}`}
							onclick={() => (leaving = user)}
						>
							<Trash2 size={12} /> remove
						</Button>
					{/if}
				</li>
			{/each}
		</ul>
	{/if}

	{#if writable}
		<form
			class="flex flex-wrap items-start gap-2"
			aria-label={`Add an owner of role ${role.name}`}
			onsubmit={(e) => {
				e.preventDefault();
				void add();
			}}
		>
			<PrincipalField bind:value={typed} label={`Owner to add to role ${role.name}`} searchable />
			<Button size="sm" type="submit" disabled={busy || !typed.trim()}>Add owner</Button>
		</form>
		<p class="text-muted-foreground">
			An owner adds and removes the people in this role, and changes nothing else about it.
		</p>
	{/if}

	{#if message}
		<Alert.Root
			live={message.ok ? 'polite' : 'assertive'}
			variant={message.ok ? 'success' : 'destructive'}
			size="sm"
		>
			<Alert.Title>{message.text}</Alert.Title>
		</Alert.Root>
	{/if}
</section>

<ConfirmWrite
	bind:about={leaving}
	title={() => `Remove an owner of role ${role.name}?`}
	actionLabel={() => 'Remove'}
	{busy}
	onconfirm={remove}
>
	{#snippet children(user)}
		<Subject value={user} /> can no longer add and remove the people in this role as its owner.
	{/snippet}
</ConfirmWrite>
