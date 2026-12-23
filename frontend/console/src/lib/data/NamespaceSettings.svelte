<script lang="ts">
	// The Settings of a namespace's page, with the writes the catalog allows this reader.
	import { Trash2 } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import { GatedAction } from '@ui-kit/core/gated-action';
	import { leafSegment } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import type { Scope } from '#lib/scope.ts';
	import SettingsMenu, { type SettingsItem } from '#lib/settings/SettingsMenu.svelte';
	import { MODIFIERS_ONLY } from '#lib/write-failed.ts';
	import AfterADrop from './AfterADrop.svelte';
	import NamespaceDropDialog from './NamespaceDropDialog.svelte';
	import NamespacePolicy from './NamespacePolicy.svelte';
	import ObjectLabels from './ObjectLabels.svelte';
	import ProtectedSwitch from './ProtectedSwitch.svelte';
	import { ProtectionOf } from './protection.svelte.ts';
	import {
		fetchNamespacePolicy,
		fetchNamespaceProtection,
		setNamespaceProtection,
	} from './remote/namespace.api.ts';

	let { ns, scope }: { ns: string; scope: Scope } = $props();

	const gates = gatesFor(
		() => ({ kind: 'namespace', id: ns }),
		['can_delete', 'can_label', 'can_set_protection'],
	);
	const mayDrop = $derived(gates.may('can_delete'));
	const mayProtect = $derived(gates.may('can_set_protection'));

	type Section = 'labels' | 'maintenance' | 'danger';
	const items = $derived.by(() => {
		const offered: SettingsItem<Section>[] = [];
		// A label is its project's, so what lies in no project can carry none.
		if (scope !== null && gates.may('can_label'))
			offered.push({
				key: 'labels',
				title: 'Labels',
				description: 'The labels it carries, of those its project defines.',
			});
		if (mayDrop)
			offered.push({
				key: 'maintenance',
				title: 'Maintenance',
				description: 'How its tables are kept small, and for how long their old versions stay.',
			});
		if (mayDrop || mayProtect)
			offered.push({
				key: 'danger',
				title: 'Protect or drop',
				description: 'What keeps the namespace, or takes it away with everything in it.',
				danger: true,
			});
		return offered;
	});

	const policyRead = $derived(mayDrop ? fetchNamespacePolicy({ namespace: ns }) : null);
	const protectionRead = $derived(mayDrop || mayProtect ? fetchNamespaceProtection(ns) : null);
	const protection = new ProtectionOf(
		() => protectionRead,
		(protect) => setNamespaceProtection({ namespace: ns, protect }),
		{ kind: 'namespace', rule: MODIFIERS_ONLY },
	);

	let dropping = $state(false);
	/** Counts the openings; the dialog's key. */
	let opening = $state(0);
</script>

<SettingsMenu of="namespace" {items}>
	{#snippet children(section)}
		{#if section === 'labels'}
			<ObjectLabels kind="namespace" id={ns} />
		{:else if section === 'maintenance'}
			{#if policyRead}<NamespacePolicy {ns} read={policyRead} changeable />{/if}
		{:else}
			<section class="flex flex-col gap-6">
				<ProtectedSwitch
					{protection}
					kind="namespace"
					name={leafSegment(ns)}
					path={catalogPath(ns)}
					stops="drop"
					may={mayProtect}
				/>
				{#if mayDrop}
					<div class="flex items-start justify-between gap-4">
						<div class="flex min-w-0 flex-col gap-1">
							<h3 class="text-sm">Drop it</h3>
							<p class="text-muted-foreground text-sm">
								Every table and namespace in it is dropped too. <AfterADrop id={ns} />
							</p>
						</div>
						<GatedAction
							allowed={!protection.on}
							reason="The namespace is protected. Clear its protection first."
						>
							<Button
								variant="destructive"
								size="sm"
								onclick={() => {
									opening += 1;
									dropping = true;
								}}
							>
								<Trash2 aria-hidden="true" /> Drop namespace
							</Button>
						</GatedAction>
					</div>
				{/if}
			</section>
		{/if}
	{/snippet}
</SettingsMenu>

{#key opening}
	<NamespaceDropDialog
		bind:open={dropping}
		{scope}
		{ns}
		onprotected={() => protection.readAgain()}
	/>
{/key}
