<script lang="ts" module>
	import { Subject } from '#lib/access/identity/index.ts';
	import type { Node, NodeProps } from '@xyflow/svelte';
	import type { NodeRole } from './graph';

	export type AccessData = {
		fgaId: string;
		fgaType: string;
		label: string;
		role: NodeRole;
		/** What put this node here ("inherited from", "EXCLUDED by"). */
		via: string | null;
	};
	export type AccessNodeType = Node<AccessData, 'access'>;
</script>

<script lang="ts">
	// One node of the access graph.
	import { Handle, Position } from '@xyflow/svelte';
	import { Boxes, Database, Folder, Package, ShieldCheck, User, Warehouse } from '@lucide/svelte';
	import { cn } from '@ui-kit/core/utils';

	let { data }: NodeProps<AccessNodeType> = $props();

	const ICONS: Record<string, typeof User> = {
		user: User,
		role: ShieldCheck,
		table: Database,
		namespace: Folder,
		warehouse: Warehouse,
		project: Boxes,
		model: Package,
	};
	const Icon = $derived(ICONS[data.fgaType] ?? Database);

	const ROLE_CLASS: Record<NodeRole, string> = {
		focus: 'border-primary bg-primary/10 text-foreground ring-2 ring-primary/30',
		path: 'border-success bg-success/10 text-foreground',
		subject: 'border-border bg-card text-foreground',
		container: 'border-border bg-card text-foreground',
		dim: 'border-border/40 bg-card/40 text-muted-foreground opacity-50',
	};

	// The model takes the access away here, so it must not look like a grant.
	const excluded = $derived(data.via?.startsWith('EXCLUDED') === true);
</script>

<div
	class={cn(
		// The placer's column is 240 px wide, and an edge's label needs the room a 180 px node leaves.
		'flex min-w-[130px] max-w-[180px] items-center gap-2 rounded-md border px-2.5 py-1.5 shadow-sm transition-opacity',
		ROLE_CLASS[data.role],
		excluded && 'border-destructive bg-destructive/10',
	)}
	data-slot="access-node"
	data-role={data.role}
>
	<Handle type="target" position={Position.Left} />
	<Icon size={13} class="shrink-0" />
	<div class="min-w-0">
		<div class="truncate text-xs"><Subject value={data.label} /></div>
		<div class="text-muted-foreground text-[0.6875rem] tracking-wider uppercase">
			{data.fgaType}{#if data.via}<span class={excluded ? 'text-destructive' : ''}>
					· {data.via}</span
				>{/if}
		</div>
	</div>
	<Handle type="source" position={Position.Right} />
</div>
