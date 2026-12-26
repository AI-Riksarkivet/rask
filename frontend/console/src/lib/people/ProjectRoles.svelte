<script lang="ts">
	// A project's roles, with the controls the reader may use to create, describe, fill and delete them. A role that git
	// declares has none.
	import { ChevronRight, Pencil, Plus, Trash2 } from '@lucide/svelte';
	import { ConfirmByName } from '@ui-kit/core/confirm-by-name';
	import { Button } from '@ui-kit/core/button';
	import * as Collapsible from '@ui-kit/core/collapsible';
	import * as Alert from '@ui-kit/core/alert';
	import { Spinner } from '@ui-kit/core/spinner';
	import { page } from '$app/state';
	import DeclaredInGit, { DECLARED_GRANT_REASON } from '#lib/data/DeclaredInGit.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import {
		deleteRole,
		describeRole,
		fetchProjectRoles,
		managedByGit,
		ROLE_DESCRIPTION_MAX,
		type ProjectRole,
	} from '#lib/remote/people.api.ts';
	import OneFieldDialog from '#lib/OneFieldDialog.svelte';
	import { refusedInWords, roleRefusedInWords } from './refused.ts';
	import { headActions } from '#lib/list/list-head.svelte.ts';
	import { ListView } from '#lib/list/list-view.svelte.ts';
	import ListBar from '#lib/list/ListBar.svelte';
	import Pager from '#lib/list/Pager.svelte';
	import RoleCreateDialog from './RoleCreateDialog.svelte';
	import RoleLine from './RoleLine.svelte';
	import RolePeople from './RolePeople.svelte';
	import NothingHere from '#lib/NothingHere.svelte';
	import ReadFailed from '#lib/ReadFailed.svelte';

	let { project }: { project: string } = $props();

	const gates = gatesFor(
		() => ({ kind: 'project', id: project }),
		['can_list_roles', 'can_create_role', 'can_read_assignments'],
	);
	const read = gates.read('can_list_roles', () => fetchProjectRoles(project));
	const answer = $derived(read.current);
	const roles = $derived(
		answer?.ok ? [...answer.data].sort((a, b) => a.name.localeCompare(b.name)) : [],
	);

	/** Whether the reader is a security admin of the project, who holds every action on its roles. The catalog's
	 *  `my-permissions` answers nothing about a role itself. */
	const manageGate = $derived(gates.of('can_read_assignments'));
	const mayManage = $derived(manageGate === 'allowed');

	const view = new ListView();
	const kept = $derived.by(() => {
		const q = view.q.toLowerCase();
		return roles.filter((r) => `${r.name} ${r.description ?? ''}`.toLowerCase().includes(q));
	});

	/** The role a link opens. */
	const linked = $derived(page.url.searchParams.get('role'));
	/** The roles the reader opened or closed. */
	let opened = $state<Record<string, boolean>>({});
	/** Whether the reader has turned a page, which until then is the one the linked role is on. */
	let turned = $state(false);

	const size = $derived(view.pagination.pageSize);
	const pages = $derived(Math.max(1, Math.ceil(kept.length / size)));
	const at = $derived.by((): number => {
		const of = turned ? -1 : kept.findIndex((r) => r.id === linked);
		return of >= 0 ? Math.floor(of / size) : Math.min(view.pagination.pageIndex, pages - 1);
	});
	const shown = $derived(kept.slice(at * size, (at + 1) * size));

	let creating = $state(false);
	headActions(() => newRole);

	let busy = $state(false);
	let message = $state<{ ok: boolean; text: string } | null>(null);

	/** The role whose description is being changed. */
	let describing = $state<ProjectRole | null>(null);
	async function describe(role: ProjectRole, text: string): Promise<string | null> {
		message = null;
		const res = await describeRole({
			project,
			role: role.id,
			name: role.name,
			description: text || null,
		});
		if (!res.ok) return refusedInWords(res, `Changing the description of role ${role.name}`);
		message = { ok: true, text: `Changed the description of role ${role.name}.` };
		return null;
	}

	/** The role whose delete is asked about. */
	let ending = $state.raw<ProjectRole | null>(null);
	let endOpen = $state(false);
	let endError = $state<string | null>(null);
	function askDelete(role: ProjectRole): void {
		ending = role;
		endError = null;
		endOpen = true;
		message = null;
	}
	async function end(): Promise<void> {
		if (busy || ending === null) return;
		const role = ending;
		busy = true;
		endError = null;
		try {
			const res = await deleteRole({ project, role: role.id, name: role.name });
			if (res.ok) {
				endOpen = false;
				message = {
					ok: true,
					text: `Deleted role ${role.name} (${res.data.tuples_revoked} grants revoked).`,
				};
			} else endError = roleRefusedInWords(res, `Deleting role ${role.name}`);
		} finally {
			busy = false;
		}
	}
</script>

{#snippet newRole()}
	{#if gates.may('can_create_role')}
		<Button onclick={() => (creating = true)}><Plus aria-hidden="true" /> New role</Button>
	{/if}
{/snippet}

<section class="flex flex-col gap-3 text-sm" data-testid="project-roles">
	{#if answer === undefined}
		<Spinner label="Reading the roles…" showLabel />
	{:else if !answer.ok && [403, 404].includes(answer.status)}
		<NothingHere>The roles of this project are for its members to see.</NothingHere>
	{:else if !answer.ok}
		<ReadFailed what="The roles" failure={answer} onretry={() => void read.refresh()} />
	{:else if roles.length === 0}
		<NothingHere>This project has no role yet.</NothingHere>
	{:else}
		<ListBar {view} noun="role" kept={kept.length} total={roles.length} />
		{#if kept.length === 0}
			<NothingHere>No role of this project matches “{view.q}”.</NothingHere>
		{/if}
		<ul class="m-0 flex list-none flex-col gap-2 p-0">
			{#each shown as role (role.id)}
				{@const git = managedByGit(role)}
				<li
					class="rounded-lg border"
					data-testid="role-row"
					{@attach (row) => {
						if (role.id === linked) row.scrollIntoView({ block: 'nearest' });
					}}
				>
					<Collapsible.Root
						bind:open={
							() => opened[role.id] ?? role.id === linked, (next) => (opened[role.id] = next)
						}
					>
						<div class={['flex items-center gap-2', { 'pr-3': git }]}>
							<Collapsible.Trigger
								class="group hover:bg-muted/50 flex min-w-0 flex-1 items-center gap-2 rounded-lg px-3 py-2.5 text-left text-sm"
							>
								<ChevronRight
									class="size-3 shrink-0 transition-transform group-data-[state=open]:rotate-90"
									aria-hidden="true"
								/>
								<span class="flex min-w-0 flex-col gap-0.5">
									<span class="flex flex-wrap items-baseline gap-x-2">
										{role.name}
										{#if role.description}
											<span class="text-muted-foreground">{role.description}</span>
										{/if}
									</span>
									<RoleLine {project} {role} {roles} />
								</span>
							</Collapsible.Trigger>
							{#if git}<DeclaredInGit reason={DECLARED_GRANT_REASON} />{/if}
						</div>
						<Collapsible.Content class="flex flex-col gap-4 border-t px-3 py-3">
							<RolePeople {project} {role} {roles} manage={manageGate} />
							{#if mayManage && !git}
								<div class="flex gap-2 border-t pt-3">
									<Button
										variant="secondary"
										size="sm"
										aria-label={`Describe role ${role.name}`}
										onclick={() => (describing = role)}
									>
										<Pencil aria-hidden="true" /> Describe
									</Button>
									<Button
										variant="destructive"
										size="sm"
										class="ml-auto"
										disabled={busy}
										aria-label={`Delete role ${role.name}`}
										onclick={() => askDelete(role)}
									>
										<Trash2 aria-hidden="true" /> Delete role
									</Button>
								</div>
							{/if}
						</Collapsible.Content>
					</Collapsible.Root>
				</li>
			{/each}
		</ul>
		<Pager
			page={at}
			{pages}
			onturn={(to) => {
				turned = true;
				view.turn({ pageIndex: to, pageSize: size });
			}}
		/>
	{/if}

	{#if message}
		<Alert.Root
			live={message.ok ? 'polite' : 'assertive'}
			variant={message.ok ? 'success' : 'destructive'}
			size="sm"
			data-testid="roles-message"
		>
			<Alert.Title>{message.text}</Alert.Title>
		</Alert.Root>
	{/if}
</section>

{#if gates.may('can_create_role')}
	<RoleCreateDialog bind:open={creating} {project} {roles} searchable={mayManage} />
{/if}

{#if describing}
	{@const role = describing}
	<OneFieldDialog
		title="Describe role {role.name}"
		explanation="What the role is for. Leave it empty for no description."
		label="Description"
		initial={role.description ?? ''}
		maxlength={ROLE_DESCRIPTION_MAX}
		action="Save description"
		save={(text) => describe(role, text)}
		onclose={() => (describing = null)}
	/>
{/if}

<ConfirmByName
	bind:open={endOpen}
	title="Delete role {ending?.name ?? ''}"
	name={ending?.name ?? ''}
	actionLabel="Delete role"
	{busy}
	error={endError}
	onconfirm={end}
>
	Whoever is in it leaves it, and every grant made to it is revoked.
</ConfirmByName>
