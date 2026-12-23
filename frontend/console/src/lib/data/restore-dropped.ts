// The two ends of a drop: a toast that says what was dropped and offers to undo it, and the restore itself.
import { toast } from '@ui-kit/core/toast';
import { goto } from '$app/navigation';
import { catalogPath } from '#lib/catalog-trail.ts';
import { shortMoment } from '#lib/moment.ts';
import { objectHref, type Scope } from '#lib/scope.ts';
import { MODIFIERS_ONLY, writeFailed } from '#lib/write-failed.ts';
import { fetchTableTasks, undropTable, type TrashEntry } from './remote/catalog.api.ts';
import { fetchNamespaceTasks, undropNamespace } from './remote/namespace.api.ts';

/** Time to read it and to reach its button. */
const SHOWN_MS = 15_000;

/** The right that restoring takes, which is the one that dropping took. */
export const RESTORE: Readonly<Record<TrashEntry['kind'], string>> = {
	table: 'can_drop',
	namespace: 'can_delete',
};

/** Restores `entry`. Answers why it was not restored, or `null`. */
export async function restore({ kind, id, uuid }: TrashEntry): Promise<string | null> {
	const answer =
		kind === 'table'
			? await undropTable({ table: id, uuid })
			: await undropNamespace({ namespace: id, uuid });
	return answer.ok
		? null
		: writeFailed(answer, {
				act: `restore this ${kind}`,
				maybe: 'it may have been restored',
				rule: MODIFIERS_ONLY,
			});
}

/** Says that `entry` was restored, with a way to it from a page that does not show it. */
export function sayRestored({ kind, id }: TrashEntry, scope?: Scope): void {
	const said = `Restored ${catalogPath(id)}`;
	if (scope === undefined) {
		toast.success(said);
		return;
	}
	toast.success(said, {
		duration: SHOWN_MS,
		action: { label: 'Open', onClick: () => void goto(objectHref(scope, kind, id)) },
	});
}

/** Says that an object was dropped, and until when it can be restored as its trash has it, with an Undo. `uuid` tells it
 *  from an older one of its name that can still be restored; without one, no Undo is offered. */
export async function sayDropped(
	{ kind, id, uuid }: Pick<TrashEntry, 'kind' | 'id'> & { uuid: string | null },
	scope: Scope,
): Promise<void> {
	const tasks = kind === 'table' ? fetchTableTasks : fetchNamespaceTasks;
	// An answer from before the drop does not list it.
	tasks.refreshIfRead(id);
	const answer = await tasks(id).catch(() => undefined);
	const entry = answer?.ok ? answer.data.find((dropped) => dropped.uuid === uuid) : undefined;
	const said = `Dropped ${catalogPath(id)}`;
	if (entry === undefined || entry.expired) {
		toast.success(said);
		return;
	}
	toast.success(said, {
		description: `It can be restored until ${shortMoment(entry.expires_at)}.`,
		duration: SHOWN_MS,
		action: {
			label: 'Undo',
			onClick: () => {
				void restore(entry).then((problem) => {
					if (problem === null) sayRestored(entry, scope);
					else toast.error(problem);
				});
			},
		},
	});
}
