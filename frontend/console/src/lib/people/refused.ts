import { unconfirmed } from '#lib/api/client.ts';
import { whyUnconfirmed } from '#lib/write-failed.ts';

type Failure = { status: number; detail: string };

/** Why the write `what`, a phrase with a capital (`Adding ada`), did not happen, in the catalog's words, or that it may
 *  have. */
export function refusedInWords(failure: Failure, what: string): string {
	return unconfirmed(failure)
		? `Not confirmed: the catalog ${whyUnconfirmed(failure)}. ${what} may have happened.`
		: `${what} was refused: ${failure.detail || `HTTP ${failure.status}`}`;
}

/** As `refusedInWords`, for a write that gives or takes away what a role gives. The catalog answers a caller who may not
 *  give that access with a missing role's 404, so its words alone would deny a role the page shows. */
export function roleRefusedInWords(failure: Failure, what: string): string {
	return failure.status === 404
		? `${what} was refused: the role is gone, or it gives access that you may not give or take away.`
		: refusedInWords(failure, what);
}
