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
	state = $state.raw<LabelIndexState>({ kind: 'loading' });

	/** Every label name in use on an object the caller can see. */
	names = $derived(this.state.kind === 'ready' ? this.state.names : []);

	of(kind: LabelScope, id: string): Carried {
		return this.state.kind === 'ready'
			? (this.state.byObject.get(objectKey(kind, id)) ?? NONE)
			: NONE;
	}

	/** Does nothing while `visible` is loading; call it again once that answers. */
	async load(visible: VisibleProjectsState): Promise<void> {
		if (visible.kind === 'loading') return;
		if (visible.kind === 'failed') {
			this.state = {
				kind: 'ready',
				byObject: new Map(),
				names: [],
				failures: [{ project: null, reason: visible.reason }],
			};
			return;
		}
		const projects = [...visible.ids];
		const answers = await Promise.all(
			projects.map(async (project) => ({ project, res: await fetchLabelledObjects(project) })),
		);
		const byObject = new Map<string, Carried>();
		const names = new Set<string>();
		const failures: LabelReadFailure[] = [];
		for (const { project, res } of answers) {
			if (!res.ok) {
				failures.push({ project, reason: readFailure('labels', res) });
				continue;
			}
			for (const o of res.data.objects) {
				byObject.set(objectKey(o.kind, o.id), {
					labels: o.labels,
					attachments: o.attachments,
				});
				for (const name of Object.keys(o.labels)) names.add(name);
			}
		}
		this.state = { kind: 'ready', byObject, names: [...names].sort(), failures };
	}
}
