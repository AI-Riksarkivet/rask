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
	#read = $state.raw<ReturnType<typeof fetchVisibleProjects> | null>(null);

	readonly state = $derived.by((): VisibleProjectsState => {
		const answer = this.#read?.current;
		if (answer === undefined) return { kind: 'loading' };
		return answer.ok
			? { kind: 'ready', ids: new Set(answer.data.map((p) => p.project)) }
			: { kind: 'failed', reason: readFailure('projects', answer) };
	});

	async load(): Promise<void> {
		this.#read = fetchVisibleProjects();
		await this.#read;
	}
}

/** Tells a list the project of each row, and the projects the caller can see. */
export class ProjectIndexRead {
	#read = $state.raw<ReturnType<typeof fetchWarehouses> | null>(null);
	readonly visible = new VisibleProjects();

	readonly state = $derived.by((): ProjectIndexState => {
		const answer = this.#read?.current;
		if (answer === undefined) return { kind: 'loading' };
		return answer.ok
			? { kind: 'ready', index: projectIndex(answer.data) }
			: { kind: 'failed', reason: readFailure('warehouses', answer) };
	});

	/** Null while loading and after the read failed. */
	readonly index = $derived(this.state.kind === 'ready' ? this.state.index : null);

	async load(): Promise<void> {
		this.#read = fetchWarehouses();
		await Promise.all([this.#read, this.visible.load()]);
	}
}
