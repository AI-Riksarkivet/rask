<script lang="ts" module>
	/** Whether git declares the project or warehouse. The catalog then answers 403 to a person who deactivates,
	 *  activates, protects or deletes it. */
	export function declaredInGit(
		record: { managed_by?: string | null } | null | undefined,
	): boolean {
		return record?.managed_by === 'git';
	}

	/** Of a member, a role or a grant. */
	export const DECLARED_GRANT_REASON =
		'It is changed in git, by its lakehouse resource; no write is offered here.';

	/** Of a project or a warehouse. */
	export const DECLARED_IN_GIT_REASON =
		'Its lifecycle is changed in git, by its lakehouse resource; the catalog refuses it here.';
</script>

<script lang="ts">
	// A "Declared in git" badge with the reason as its tooltip.
	import { Badge } from '@ui-kit/core/badge';
	import * as Tooltip from '@ui-kit/core/tooltip';

	let { reason = DECLARED_IN_GIT_REASON }: { reason?: string } = $props();
</script>

<Tooltip.Provider>
	<Tooltip.Root>
		<Tooltip.Trigger>
			{#snippet child({ props })}
				<Badge variant="outline" {...props} tabindex={0}
					>Declared in git<span class="sr-only">. {reason}</span></Badge
				>
			{/snippet}
		</Tooltip.Trigger>
		<Tooltip.Content>{reason}</Tooltip.Content>
	</Tooltip.Root>
</Tooltip.Provider>
