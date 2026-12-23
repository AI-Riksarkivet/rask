<script lang="ts">
	/** A list's label filter. The page holds its value, in the URL as `?label=<name>`. */
	import { Select } from '@ui-kit/core/select';
	import { labelOptions } from './labels.ts';

	let {
		value,
		names,
		onchange,
	}: { value: string; names: readonly string[]; onchange: (label: string) => void } = $props();

	function choose(label: string): void {
		if (label !== value) onchange(label);
	}
</script>

<label class="text-muted-foreground inline-flex items-center gap-2 text-sm">
	Label
	<Select
		{value}
		ariaLabel="Label filter"
		placeholder="Any label"
		options={labelOptions(names, value)}
		onValueChange={choose}
	/>
</label>
