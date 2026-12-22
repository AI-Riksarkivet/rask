<script lang="ts">
	/**
	 * Says which projects' labels a list could not read: their rows look unlabelled, and a label filter hides them.
	 * A failure to read the projects themselves (`project: null`) is said only while a filter is on.
	 */
	import * as Alert from '@ui-kit/core/alert';
	import type { LabelReadFailure } from './label-index.svelte.ts';

	let { failures, filtering }: { failures: readonly LabelReadFailure[]; filtering: boolean } =
		$props();

	const shown = $derived(failures.filter((f) => f.project !== null || filtering));
</script>

{#if shown.length > 0}
	<Alert.Root
		variant="warning"
		size="sm"
		role="status"
		class="mb-2 text-[0.8125rem]"
		data-testid="label-read-notice"
	>
		<Alert.Description class="text-foreground">
			{#each shown as f (f.project)}
				<p>
					{#if f.project === null}
						No labels could be read ({f.reason}){filtering
							? ', so the filter cannot find what carries the label'
							: ''}.
					{:else}
						The labels of project <code class="font-mono">{f.project}</code> could not be read ({f.reason}){filtering
							? ', so an object there carrying the label may be missing'
							: ''}.
					{/if}
				</p>
			{/each}
		</Alert.Description>
	</Alert.Root>
{/if}
