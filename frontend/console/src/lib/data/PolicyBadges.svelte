<script lang="ts">
	// What a maintenance policy sets, a badge for each setting.
	import { Badge } from '@ui-kit/core/badge';
	import { plural } from '#lib/plural.ts';

	let {
		policy,
	}: {
		policy: {
			retention_days?: number | null;
			retain_versions?: number | null;
			compact_interval_hours?: number | null;
			target_rows_per_fragment?: number | null;
			compact_enabled: boolean;
		};
	} = $props();

	const settings = $derived([
		...(policy.retention_days ? [`Keep ${plural(policy.retention_days, 'day')}`] : []),
		...(policy.retain_versions ? [`Keep the newest ${policy.retain_versions}`] : []),
		...(policy.compact_interval_hours
			? [`Every ${plural(policy.compact_interval_hours, 'hour')}`]
			: []),
		...(policy.target_rows_per_fragment
			? [`${policy.target_rows_per_fragment} rows per fragment`]
			: []),
	]);
</script>

{#each settings as setting (setting)}
	<Badge variant="secondary">{setting}</Badge>
{/each}
{#if !policy.compact_enabled}<Badge variant="warning">Maintenance off</Badge>{/if}
