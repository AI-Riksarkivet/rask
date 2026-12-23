<script lang="ts">
	// The one line of a section that has nothing to show.
	import * as Empty from '@ui-kit/core/empty';
	import type { ComponentProps } from 'svelte';

	let { children, class: className, ...rest }: ComponentProps<typeof Empty.Root> = $props();
</script>

<Empty.Root size="sm" align="start" class={['flex-none py-0', className]} {...rest}>
	<Empty.Description class="group-data-[size=sm]/empty:text-sm">
		{@render children?.()}
	</Empty.Description>
</Empty.Root>
