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
	type SettingsSection = (typeof ORDER)[number];
</script>

<script lang="ts">
	// The Settings of a table's page, with the writes the catalog allows this reader.
	import type { EffectivePolicy, Policy } from '#lib/policies.ts';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import type { Scope } from '#lib/scope.ts';
	import SettingsMenu from '#lib/settings/SettingsMenu.svelte';
	import TableProperties from '../TableProperties.svelte';
	import DangerZone from './DangerZone.svelte';
	import IndexesSection from './IndexesSection.svelte';
	import InsertRowsSection from './InsertRowsSection.svelte';
	import OldVersions from './OldVersions.svelte';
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

	const SECTIONS: Record<
		SettingsSection,
		{ title: string; description: string; danger?: boolean }
	> = {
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
			title: 'Old versions',
			description: 'For how long they are kept, and removing some now to free space.',
		},
		danger: {
			title: 'Rename, protect or drop',
			description: 'What changes the table as a whole, or takes it away.',
			danger: true,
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
	const offered = $derived(
		ORDER.filter((key) => NEEDS[key].some(gates.may)).map((key) => ({ key, ...SECTIONS[key] })),
	);
</script>

<SettingsMenu of="table" items={offered}>
	{#snippet children(section)}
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
						This table could not be read again, so its properties are not offered: an editor filled
						from an earlier answer could write old values back. Reload to try again.
					</p>
				{/if}
			{:else if section === 'insert'}
				<InsertRowsSection {table} {onchanged} />
			{:else if section === 'rows'}
				<RowOpsSection {table} {onchanged} />
			{:else if section === 'indexes'}
				<IndexesSection {table} {indexes} {onchanged} />
			{:else if section === 'maintenance'}
				<OldVersions {table} {policy} {effectivePolicy} {policyUnavailable} {onchanged} />
			{:else if section === 'danger'}
				<DangerZone {table} {scope} />
			{/if}
		{/key}
	{/snippet}
</SettingsMenu>
