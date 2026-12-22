/** Why a write of `what` did not happen, in the catalog's words, or that it may have when nothing answered. */
export function refusedInWords(status: number, detail: string, what: string): string {
	return status === 0
		? `Not confirmed: the catalog did not answer, so ${what} may have happened.`
		: `${what} was refused: ${detail || `HTTP ${status}`}`;
}

/** As `refusedInWords`, for a write that gives or takes away what a role gives. The catalog answers a caller who may not
 *  give that access with a missing role's 404, so its words alone would deny a role the page shows. */
export function roleRefusedInWords(status: number, detail: string, what: string): string {
	return status === 404
		? `${what} was refused: the role is gone, or it gives access that you may not give or take away.`
		: refusedInWords(status, detail, what);
}
