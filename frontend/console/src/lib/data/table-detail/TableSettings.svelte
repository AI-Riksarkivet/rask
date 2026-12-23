<script lang="ts" module>
	/** In the menu's order. */
	const ORDER = [
		'columns',
		'properties',
		'insert',
		'rows',
		'indexes',
		'maintenance',
		'danger',
	] as const;
	export type SettingsSection = (typeof ORDER)[number];
</script>

<script lang="ts">
	// The Settings menu of a table's page, with the writes the catalog allows this reader. Each item opens a side panel,
	// and closing it drops what was typed there.
	import * as DropdownMenu from '@ui-kit/core/dropdown-menu';
	import * as Sheet from '@ui-kit/core/sheet';
	import { Button } from '@ui-kit/core/button';
	import { Settings } from '@lucide/svelte';
	import type { EffectivePolicy, Policy } from '#lib/policies.ts';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import type { Scope } from '#lib/scope.ts';
	import TableProperties from '../TableProperties.svelte';
	import DangerZone from './DangerZone.svelte';
	import IndexesSection from './IndexesSection.svelte';
	import InsertRowsSection from './InsertRowsSection.svelte';
	import MaintenanceSection from './MaintenanceSection.svelte';
	import RowOpsSection from './RowOpsSection.svelte';
	import SchemaEditor from './SchemaEditor.svelte';
	import type { SchemaField } from './type-name';

	let {
		table,
		scope,
		fields,
		tableMeta,
		propertiesReady,
		indexes,
		policy,
		effectivePolicy,
		policyUnavailable,
		onchanged,
	}: {
		table: string;
		scope: Scope;
		fields: SchemaField[];
		tableMeta: Record<string, string>;
		/** False while `tableMeta` may be an earlier visit's answer, which the properties editor must not start from. */
		propertiesReady: boolean;
		/** `null` where they could not be read. */
		indexes: { index_name?: string; columns?: string[]; index_type?: string | null }[] | null;
		policy: Policy | null;
		effectivePolicy: EffectivePolicy | null;
		policyUnavailable: boolean;
		onchanged: () => Promise<void>;
	} = $props();

	const SECTIONS: Record<SettingsSection, { title: string; description: string }> = {
		columns: {
			title: 'Columns',
			description:
				'Add, rename, change the type of, or drop a column. Each change writes a new version.',
		},
		properties: {
			title: 'Properties',
			description: 'What the table and its columns carry beside their data, as key and value.',
		},
		insert: { title: 'Add rows', description: 'Append rows to the table, as JSON.' },
		rows: {
			title: 'Update or delete rows',
			description: 'Set a column to a SQL expression, or delete rows, where a filter matches.',
		},
		indexes: { title: 'Indexes', description: 'The indexes on the table, and dropping one.' },
		maintenance: {
			title: 'Maintenance policy',
			description: 'How often the table is maintained and how long old versions are kept.',
		},
		danger: {
			title: 'Rename, protect or drop',
			description: 'Rename the table, protect it from a drop, deregister it, or drop it.',
		},
	};

	/** The rights a section's writes ask. One of them opens it, and it shows the writes that are allowed. */
	const NEEDS: Record<SettingsSection, readonly string[]> = {
		columns: ['can_write_data'],
		properties: ['can_write_data', 'can_classify'],
		insert: ['can_write_data'],
		rows: ['can_write_data'],
		indexes: ['can_write_data'],
		maintenance: ['can_drop'],
		danger: ['can_drop', 'can_deregister', 'can_set_protection'],
	};
	const gates = gatesFor(
		() => ({ kind: 'table', id: table }),
		[...new Set(Object.values(NEEDS).flat())],
	);
	const offered = $derived(ORDER.filter((key) => NEEDS[key].some(gates.may)));

	let section = $state<SettingsSection | null>(null);
	const open = $derived(section !== null);
	const shown = $derived(section === null ? null : SECTIONS[section]);
	let panel = $state<HTMLElement | null>(null);
</script>

<WriteGateNote gates={gates.all} />
{#if offered.length > 0}
	<DropdownMenu.Root>
		<DropdownMenu.Trigger>
			{#snippet child({ props })}
				<Button {...props} variant="secondary" size="sm" data-testid="table-settings">
					<Settings aria-hidden="true" /> Settings
				</Button>
			{/snippet}
		</DropdownMenu.Trigger>
		<DropdownMenu.Content align="end" class="min-w-56">
			<DropdownMenu.Label>Table settings</DropdownMenu.Label>
			{#each offered as key (key)}
				{#if key === 'danger' && offered.length > 1}<DropdownMenu.Separator />{/if}
				<DropdownMenu.Item
					onSelect={() => (section = key)}
					class={key === 'danger' ? 'text-destructive-ink' : undefined}
					>{SECTIONS[key].title}…</DropdownMenu.Item
				>
			{/each}
		</DropdownMenu.Content>
	</DropdownMenu.Root>
{/if}

<Sheet.Root
	{open}
	onOpenChange={(next) => {
		if (!next) section = null;
	}}
>
	<Sheet.Content
		bind:ref={panel}
		side="right"
		class="w-full overflow-y-auto outline-none data-[side=right]:sm:max-w-2xl"
		onOpenAutoFocus={(event) => {
			// The rename field comes only once the catalog has answered, so the first control here can be the one that
			// takes the table away.
			if (section !== 'danger') return;
			event.preventDefault();
			panel?.focus();
		}}
	>
		{#if shown}
			<Sheet.Header>
				<Sheet.Title>{shown.title}</Sheet.Title>
				<Sheet.Description>{shown.description}</Sheet.Description>
			</Sheet.Header>
		{/if}
		<div class="px-4 pb-6" data-testid="settings-panel">
			{#key table}
				{#if section === 'columns'}
					<SchemaEditor {table} {fields} {onchanged} />
				{:else if section === 'properties'}
					{#if propertiesReady}
						<TableProperties
							{table}
							{fields}
							{tableMeta}
							mayWrite={gates.may('can_write_data')}
							mayClassify={gates.may('can_classify')}
							onchange={onchanged}
						/>
					{:else}
						<p class="text-muted-foreground text-sm" data-testid="properties-unread">
							This table could not be read again, so its properties are not offered: an editor
							filled from an earlier answer could write old values back. Reload to try again.
						</p>
					{/if}
				{:else if section === 'insert'}
					<InsertRowsSection {table} {onchanged} />
				{:else if section === 'rows'}
					<RowOpsSection {table} {onchanged} />
				{:else if section === 'indexes'}
					<IndexesSection {table} {indexes} {onchanged} />
				{:else if section === 'maintenance'}
					<MaintenanceSection {table} {policy} {effectivePolicy} {policyUnavailable} {onchanged} />
				{:else if section === 'danger'}
					<DangerZone {table} {scope} />
				{/if}
			{/key}
		</div>
	</Sheet.Content>
</Sheet.Root>
