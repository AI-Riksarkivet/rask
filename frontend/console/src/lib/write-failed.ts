// What a write that did not succeed says to the person who asked for it.
import { refusedAsProtected, unconfirmed, type ApiFailure } from './api/client.ts';
import { asSentence } from './sentence.ts';

/** The rule for what renames, restores or takes away. */
export const MODIFIERS_ONLY = 'only a modifier or an owner of it may';

export interface Asked {
	/** After "to": `drop this table`. */
	act: string;
	/** What may have happened where no answer tells: `it may have been dropped`. */
	maybe: string;
	/** Who may do it: `only an admin of its project may`. */
	rule: string;
	/** Said where another object has the name that was asked for: `A branch of that name already exists.` */
	taken?: string;
	/** Set where the catalog makes it once however often it is sent: under one idempotency key, or as the door promises. */
	repeatable?: boolean;
}

/** The spec's codes for a name that another namespace, table, tag or branch has. */
const NAME_TAKEN: ReadonlySet<number | undefined> = new Set([2, 5, 9, 23]);

/** Why a write is `unconfirmed`, after "the catalog". */
export const whyUnconfirmed = ({ status }: { status: number }): string =>
	status === 0 ? 'did not answer' : `failed (HTTP ${status})`;

export function writeFailed(
	failure: ApiFailure,
	{ act, maybe, rule, taken, repeatable }: Asked,
): string {
	const { status, detail, code } = failure;
	if (unconfirmed(failure)) {
		const next = repeatable ? 'Trying again is safe: it is done once.' : 'Reload to see.';
		return `Not confirmed: the catalog ${whyUnconfirmed(failure)}, so ${maybe}. ${next}`;
	}
	if (status === 401) return `Sign in to ${act}.`;
	if (status === 403) return `You may not ${act}: ${rule}.`;
	if (refusedAsProtected(failure)) return 'It is protected: clear its protection first.';
	if (taken !== undefined && NAME_TAKEN.has(code)) return taken;
	return asSentence(`The catalog refused it: ${detail}`);
}
