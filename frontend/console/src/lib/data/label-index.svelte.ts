/**
 * The labels a catalog list shows and filters by, read from each project the caller can see. An object in a
 * project the caller is no member of shows no label. A list must say which projects are in `failures`, or their
 * objects read as unlabelled.
 */
import { fetchLabelledObjects } from './remote/labels.api.ts';
import { objectKey, type LabelScope, type ObjectLabels } from './labels.ts';
import { readFailure, type VisibleProjectsState } from './project-of.ts';

/** `project` is null when the list of projects itself could not be read. */
export type LabelReadFailure = { project: string | null; reason: string };

/** What a list shows of one object's labels. */
type Carried = Pick<ObjectLabels, 'labels' | 'attachments'>;

export type LabelIndexState =
	| { kind: 'loading' }
	| {
			kind: 'ready';
			byObject: ReadonlyMap<string, Carried>;
			names: readonly string[];
			failures: readonly LabelReadFailure[];
	  };

const NONE: Carried = { labels: {}, attachments: {} };

export class LabelIndexRead {
	readonly #visible: () => VisibleProjectsState;
	/** Null until the projects are known. Each answer about the projects reads their labels again. */
	#reads = $derived.by(() => {
		const visible = this.#visible();
		if (visible.kind === 'loading') return null;
		return visible.kind === 'failed'
			? { unlisted: visible.reason }
			: [...visible.ids].map((project) => ({ project, read: fetchLabelledObjects(project) }));
	});

	constructor(visible: () => VisibleProjectsState) {
		this.#visible = visible;
	}

	state = $derived.by((): LabelIndexState => {
		const byObject = new Map<string, Carried>();
		const names = new Set<string>();
		const failures: LabelReadFailure[] = [];
		if (this.#reads === null) return { kind: 'loading' };
		if ('unlisted' in this.#reads) {
			failures.push({ project: null, reason: this.#reads.unlisted });
			return { kind: 'ready', byObject, names: [], failures };
		}
		for (const { project, read } of this.#reads) {
			const answer = read.current;
			if (answer === undefined) return { kind: 'loading' };
			if (!answer.ok) {
				failures.push({ project, reason: readFailure('labels', answer) });
				continue;
			}
			for (const o of answer.data.objects) {
				byObject.set(objectKey(o.kind, o.id), { labels: o.labels, attachments: o.attachments });
				for (const name of Object.keys(o.labels)) names.add(name);
			}
		}
		return { kind: 'ready', byObject, names: [...names].sort(), failures };
	});

	/** Every label name in use on an object the caller can see. */
	names = $derived(this.state.kind === 'ready' ? this.state.names : []);

	of(kind: LabelScope, id: string): Carried {
		return this.state.kind === 'ready'
			? (this.state.byObject.get(objectKey(kind, id)) ?? NONE)
			: NONE;
	}
}
