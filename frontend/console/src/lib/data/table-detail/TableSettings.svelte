<script lang="ts" module>
	export type SettingsSection =
		| 'columns'
		| 'properties'
		| 'insert'
		| 'rows'
		| 'indexes'
		| 'maintenance'
		| 'danger';
</script>

<script lang="ts">
	// The Settings menu of a table's page. Each item opens a side panel, and closing it drops what was typed there.
	import * as DropdownMenu from '@ui-kit/core/dropdown-menu';
	import * as Sheet from '@ui-kit/core/sheet';
	import { Button } from '@ui-kit/core/button';
	import { Settings } from '@lucide/svelte';
	import type { EffectivePolicy, Policy } from '#lib/policies.ts';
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
			description: 'The table’s own properties and each column’s, as key and value.',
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

	let section = $state<SettingsSection | null>(null);
	const open = $derived(section !== null);
	const shown = $derived(section === null ? null : SECTIONS[section]);
</script>

<DropdownMenu.Root>
	<DropdownMenu.Trigger>
		{#snippet child({ props })}
			<Button {...props} variant="outline" size="sm" data-testid="table-settings">
				<Settings aria-hidden="true" /> Settings
			</Button>
		{/snippet}
	</DropdownMenu.Trigger>
	<DropdownMenu.Content align="end" class="min-w-56">
		<DropdownMenu.Label>Table settings</DropdownMenu.Label>
		{#each ['columns', 'properties', 'insert', 'rows', 'indexes', 'maintenance'] as const as key (key)}
			<DropdownMenu.Item onSelect={() => (section = key)}>{SECTIONS[key].title}…</DropdownMenu.Item>
		{/each}
		<DropdownMenu.Separator />
		<DropdownMenu.Item onSelect={() => (section = 'danger')} class="text-destructive-ink"
			>{SECTIONS.danger.title}…</DropdownMenu.Item
		>
	</DropdownMenu.Content>
</DropdownMenu.Root>

<Sheet.Root
	{open}
	onOpenChange={(next) => {
		if (!next) section = null;
	}}
>
	<Sheet.Content side="right" class="w-full overflow-y-auto data-[side=right]:sm:max-w-2xl">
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
						<TableProperties {table} {fields} {tableMeta} onchange={onchanged} />
					{:else}
						<p class="text-muted-foreground text-[0.8125rem]" data-testid="properties-unread">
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
