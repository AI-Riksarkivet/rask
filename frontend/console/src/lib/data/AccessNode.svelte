<script lang="ts" module>
	import { Subject } from '#lib/access/identity/index.ts';
	import type { Node, NodeProps } from '@xyflow/svelte';

	export type AccessData = {
		fgaId: string; // the full FGA id, e.g. user:alice / table:db1$t / role:eng#assignee
		fgaType: string; // user | role | table | namespace | warehouse | project
		label: string; // the id without its type prefix
		focus: boolean; // the object the graph is centred on
		selected: boolean;
	};
	export type AccessNodeType = Node<AccessData, 'access'>;
</script>

<script lang="ts">
	import { Handle, Position } from '@xyflow/svelte';
	import {
		Boxes,
		Database,
		Folder,
		ShieldCheck,
		User,
		Warehouse as WarehouseIcon,
	} from '@lucide/svelte';
	import { pop } from '@riksarkivet/ui/motion';

	let { data }: NodeProps<AccessNodeType> = $props();

	// An icon per FGA type.
	const ICONS: Record<string, typeof User> = {
		user: User,
		role: ShieldCheck,
		table: Database,
		namespace: Folder,
		warehouse: WarehouseIcon,
		project: Boxes,
	};
	const Icon = $derived(ICONS[data.fgaType] ?? Database);
	const kind = $derived(
		['user', 'role'].includes(data.fgaType) ? 'subject' : data.focus ? 'focus' : 'container',
	);
	// The border carries the kind, from the tokens so it follows every theme: a subject (who) the
	// primary, the focus object the warning tone, a container the muted ink.
	const BORDER: Record<string, string> = {
		subject: 'border-primary',
		focus: 'border-2 border-warning',
		container: 'border-muted-foreground',
	};
</script>

<div
	class={[
		'text-foreground flex max-w-[200px] min-w-[120px] items-center gap-[7px] rounded-sm border-[1.5px] bg-linear-to-b from-muted to-card px-2.5 py-1.5 shadow-md',
		BORDER[kind],
		data.selected && 'outline-success outline-2 outline-offset-2',
	]}
	{@attach pop(data.fgaId)}
>
	<Handle type="target" position={Position.Left} />
	<Icon size={13} />
	<div class="min-w-0">
		<!-- #87: node labels carry raw OIDC subs; Subject keeps the full value on `title`. -->
		<div class="truncate text-xs"><Subject value={data.label} /></div>
		<div class="text-muted-foreground text-[0.6875rem] tracking-[0.05em] uppercase">
			{data.fgaType}
		</div>
	</div>
	<Handle type="source" position={Position.Right} />
</div>
