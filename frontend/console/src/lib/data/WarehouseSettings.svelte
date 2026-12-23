<script lang="ts">
	// The Settings of a warehouse's page, for a reader who may use them. One that git declares has none.
	import { Trash2 } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import { GatedAction } from '@ui-kit/core/gated-action';
	import type { ApiResult } from '#lib/api/client.ts';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import SettingsMenu, { type SettingsItem } from '#lib/settings/SettingsMenu.svelte';
	import type { Warehouse } from './catalog';
	import { declaredInGit } from './DeclaredInGit.svelte';
	import ProtectedSwitch from './ProtectedSwitch.svelte';
	import { ProtectionOf } from './protection.svelte.ts';
	import { fetchWarehouse, setWarehouseProtection } from './remote/warehouses.api.ts';
	import WarehouseDeleteDialog from './WarehouseDeleteDialog.svelte';
	import WarehouseState from './WarehouseState.svelte';

	let { warehouse }: { warehouse: Warehouse } = $props();

	const id = $derived(warehouse.id);
	const git = $derived(declaredInGit(warehouse));

	const gates = gatesFor(
		() => (git ? null : { kind: 'project', id: warehouse.project }),
		['can_create_warehouse', 'can_administer'],
	);
	type Section = 'state' | 'danger';
	const items = $derived.by((): SettingsItem<Section>[] => [
		...(gates.may('can_create_warehouse')
			? [
					{
						key: 'state' as const,
						title: 'Stop or start',
						description: 'Whether the catalog reads and writes what is in the warehouse.',
					},
				]
			: []),
		...(gates.may('can_administer')
			? [
					{
						key: 'danger' as const,
						title: 'Protect or delete',
						description: 'What keeps the warehouse, or takes it away.',
						danger: true,
					},
				]
			: []),
	]);

	const RULE = 'only an admin of its project may';
	/** The catalog answers a refused change 404, so that it does not tell whether the warehouse exists. */
	const refused = <T>(res: ApiResult<T>): ApiResult<T> =>
		!res.ok && res.status === 404 ? { ...res, status: 403 } : res;

	const recordRead = $derived(fetchWarehouse(id));
	const protection = new ProtectionOf(
		() => ({
			current: {
				ok: true,
				data: { id, protected: warehouse.protected === true, set_by: warehouse.protected_by },
			},
			refresh: () => recordRead.refresh(),
		}),
		async (protect) => refused(await setWarehouseProtection({ id, protect })),
		{ kind: 'warehouse', rule: RULE },
	);

	let deleting = $state(false);
	/** Counts the openings; the dialog's key. */
	let opening = $state(0);
</script>

<SettingsMenu of="warehouse" {items}>
	{#snippet children(section)}
		{#if section === 'state'}
			<WarehouseState {warehouse} rule={RULE} />
		{:else}
			<section class="flex flex-col gap-6">
				<ProtectedSwitch {protection} kind="warehouse" name={id} path={id} stops="delete" may />
				<div class="flex items-start justify-between gap-4">
					<div class="flex min-w-0 flex-col gap-1">
						<h3 class="text-sm">Delete it</h3>
						<p class="text-muted-foreground text-sm">
							The warehouse leaves the catalog, with who may reach it. You choose whether its bucket
							goes too.
						</p>
					</div>
					<GatedAction
						allowed={!protection.on}
						reason="The warehouse is protected. Clear its protection first."
					>
						<Button
							variant="destructive"
							size="sm"
							onclick={() => {
								opening += 1;
								deleting = true;
							}}
						>
							<Trash2 aria-hidden="true" /> Delete warehouse
						</Button>
					</GatedAction>
				</div>
			</section>
		{/if}
	{/snippet}
</SettingsMenu>

{#key opening}
	<WarehouseDeleteDialog
		bind:open={deleting}
		{warehouse}
		onprotected={() => protection.readAgain()}
	/>
{/key}
