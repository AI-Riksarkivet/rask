import { fetchVisibleProjects } from '#lib/remote/warehouses.api.ts';
import { fetchWarehouses } from './remote/warehouses.api.ts';
import {
	projectIndex,
	readFailure,
	type ProjectIndexState,
	type VisibleProjectsState,
} from './project-of.ts';

/** The projects the caller is a member of; an estate observer sees all. A grant on a table needs no membership,
 *  so the caller may reach a project that is not here. */
export class VisibleProjects {
	state = $state.raw<VisibleProjectsState>({ kind: 'loading' });
	/** Empty while the read is out and after it failed. */
	ids = $derived(this.state.kind === 'ready' ? [...this.state.ids] : []);

	async load(): Promise<void> {
		const res = await fetchVisibleProjects();
		this.state = res.ok
			? { kind: 'ready', ids: new Set(res.data.map((p) => p.project)) }
			: { kind: 'failed', reason: readFailure('projects', res) };
	}
}

/** Tells a list the project of each row, and the projects the caller can see. */
export class ProjectIndexRead {
	state = $state.raw<ProjectIndexState>({ kind: 'loading' });
	readonly visible = new VisibleProjects();

	/** Null while loading and after the read failed. */
	index = $derived(this.state.kind === 'ready' ? this.state.index : null);

	async load(): Promise<void> {
		const [warehouses] = await Promise.all([fetchWarehouses(), this.visible.load()]);
		this.state = warehouses.ok
			? { kind: 'ready', index: projectIndex(warehouses.data) }
			: { kind: 'failed', reason: readFailure('warehouses', warehouses) };
	}
}
