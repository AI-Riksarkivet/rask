/** What happened in one project: the commits to its tables and, for an estate admin, its governance changes. */
import { page } from '$app/state';
import type { ControlEvent, FeedEntry } from '#lib/admin/control.ts';
import type { ApiResult } from '#lib/api/client.ts';
import { warehouseOf } from '#lib/api/identifiers.ts';
import { isEstateAdmin } from '#lib/estate-admin.ts';
import { controlFeed, type ControlFeed } from '#lib/live/feeds.api.ts';
import { commitTick, liveRead } from '#lib/live/tick.svelte.ts';
import { changeOf, changeOfCommit, type Change } from './change.ts';
import { settled } from './list.ts';
import { fetchProjectCommits, type ProjectCommitsPage } from './project-commits.api.ts';

type Answer = ApiResult<ProjectCommitsPage>;

/** One page of the commits. Each page after the first starts where the one before it ends, so that no commit falls between
 *  two of them when new ones move the first. */
class CommitPage {
	#last: Answer | undefined;
	readonly #project: string;
	readonly #token: () => string | null | undefined;
	constructor(project: string, token: () => string | null | undefined) {
		this.#project = project;
		this.#token = token;
	}
	readonly #read = $derived.by(() => {
		const token = this.#token();
		return token === undefined ? null : fetchProjectCommits({ project: this.#project, token });
	});
	/** The last answer while a new one is out. */
	readonly answer = $derived.by((): Answer | undefined => {
		const answer = this.#read?.current;
		if (answer !== undefined) this.#last = answer;
		return this.#read === null ? undefined : (answer ?? this.#last);
	});
	/** Where the next page starts; `null` after the last one. */
	readonly next = $derived(this.answer?.ok ? (this.answer.data.page_token ?? null) : undefined);
	/** Whether it is read for the first time. */
	readonly reading = $derived(this.#read !== null && this.answer === undefined);

	refresh(): void {
		void this.#read?.refresh();
	}
}

const eventsIn = (entries: readonly FeedEntry[]): ControlEvent[] =>
	entries.flatMap((entry) => (entry.kind === 'event' ? [entry.event] : []));

/** Whether an event is about the project, its roles, its labels, its warehouses or what lies in them. An event names a
 *  table, a namespace, a role or a label by its uuid. The first two carry the name they had, and the others their
 *  project. */
const isOf =
	(project: string, warehouses: readonly string[]) =>
	({ object_id, object_name, extra }: ControlEvent): boolean =>
		object_id === `project:${project}` ||
		extra['project'] === project ||
		warehouses.some((w) => object_id === `warehouse:${w}`) ||
		(typeof object_name === 'string' && warehouses.includes(warehouseOf(object_name)));

/** Make it while a component starts, one for each project. */
export class ProjectChanges {
	readonly #project: string;
	readonly #warehouses: () => readonly string[];
	#pages = $state.raw<readonly CommitPage[]>([]);
	#feed = $state.raw<{ readonly current: ControlFeed | undefined } | null>(null);

	constructor(project: string, warehouses: () => readonly string[]) {
		this.#project = project;
		this.#warehouses = warehouses;
		this.#pages = [new CommitPage(project, () => null)];
		if (this.admin) this.#feed = controlFeed();
		let first = true;
		liveRead(commitTick, () => {
			// The first call is the page's own opening, which has just read it.
			if (!first) this.refresh();
			first = false;
		});
	}

	/** Only an estate admin may read the governance changes. */
	readonly admin = $derived(isEstateAdmin(page.data.me));
	readonly #answers = $derived(this.#pages.map((p) => p.answer));
	readonly #commits = $derived(this.#answers.flatMap((a) => (a?.ok ? a.data.commits : [])));
	readonly #entries = $derived(this.#feed?.current?.entries ?? []);

	readonly changes = $derived.by((): Change[] => {
		const mine = isOf(this.#project, this.#warehouses());
		return settled([
			...eventsIn(this.#entries).filter(mine).map(changeOf),
			...this.#commits.map(changeOfCommit),
		]);
	});
	/** Whether a part of the list was never answered yet. */
	readonly opening = $derived(
		this.#pages[0]?.reading === true || (this.#feed !== null && this.#feed.current === undefined),
	);
	readonly commitsFailure = $derived(this.#answers.find((a) => a !== undefined && !a.ok));
	readonly feedFailure = $derived(this.#feed?.current?.failure ?? null);
	/** Whether the reader may see every table that was written. */
	readonly complete = $derived(this.#answers.every((a) => !a?.ok || a.data.complete));
	readonly #next = $derived(this.#pages.at(-1)?.next);
	readonly hasOlder = $derived(typeof this.#next === 'string' && this.#next !== '');
	readonly readingOlder = $derived(this.#pages.length > 1 && this.#pages.at(-1)?.reading === true);

	/** The moment before which the governance changes are missing while the writes go on. The writes have none of the kind:
	 *  their pages go by when the catalog recorded a commit, which can be long after it was made, and a page does not say
	 *  when that was. */
	readonly border = $derived.by((): { at: number; text: string } | null => {
		const oldest = eventsIn(this.#entries).at(-1);
		return oldest === undefined
			? null
			: {
					at: Date.parse(oldest.occurred_at),
					text: 'Older governance changes are not read here. Further back, this list has only writes.',
				};
	});

	readonly refresh = (): void => {
		for (const p of this.#pages) p.refresh();
	};
	readonly showOlder = (): void => {
		const last = this.#pages.at(-1);
		if (last !== undefined)
			this.#pages = [...this.#pages, new CommitPage(this.#project, () => last.next)];
	};
}
