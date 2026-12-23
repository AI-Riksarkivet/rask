<script lang="ts">
	// Says that a warehouse is deactivated, where the catalog refuses to open something in it for that reason. The text
	// names nothing in the warehouse, so it does not tell whether what was asked for exists.
	import * as Alert from '@ui-kit/core/alert';

	let { warehouse }: { warehouse: string } = $props();
</script>

<Alert.Root variant="warning" size="sm" class="mb-6 text-sm" data-testid="warehouse-deactivated">
	<Alert.Title>Warehouse <span class="font-mono">{warehouse}</span> is deactivated</Alert.Title>
	<Alert.Description>
		The catalog refuses every read and write of what is in it until a project admin activates it
		again. Its data and its grants stay.
	</Alert.Description>
</Alert.Root>
