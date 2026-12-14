<script lang="ts" module>
	/** Whether git declares a project or warehouse record (ADR 0235): a lakehouse resource the rask
	 *  operator reconciles declares it, and the catalog refuses its lifecycle doors (deactivate,
	 *  activate, protection, delete) to everyone else with a 403, so a page offers none of them. */
	export function declaredInGit(
		record: { managed_by?: string | null } | null | undefined,
	): boolean {
		return record?.managed_by === 'git';
	}

	/** Why a member, role or grant git declares offers no write here: the declaring identity alone
	 *  changes it, from the declaration in git. */
	export const DECLARED_GRANT_REASON =
		'It is changed in git, by its lakehouse resource; no write is offered here.';

	/** Why a control on a git-declared object is disabled, in the words a disabled control carries. */
	export const DECLARED_IN_GIT_REASON =
		'Its lifecycle is changed in git, by its lakehouse resource; the catalog refuses it here.';
</script>

<script lang="ts">
	// The plain marker of a git-declared project or warehouse. Its `id` lets a disabled control name it
	// as its description, so the reason reaches a keyboard and a screen reader, not only a hover. The
	// reason is also its tooltip, which a keyboard reaches by focusing the badge.
	import { Badge } from '@riksarkivet/ui/badge';
	import * as Tooltip from '@riksarkivet/ui/tooltip';

	let { id, reason = DECLARED_IN_GIT_REASON }: { id?: string; reason?: string } = $props();
</script>

<Tooltip.Provider>
	<Tooltip.Root>
		<Tooltip.Trigger>
			{#snippet child({ props })}
				<Badge variant="outline" {...props} {...id ? { id } : {}} tabindex={0}
					>Declared in git<span class="sr-only">. {reason}</span></Badge
				>
			{/snippet}
		</Tooltip.Trigger>
		<Tooltip.Content>{reason}</Tooltip.Content>
	</Tooltip.Root>
</Tooltip.Provider>
