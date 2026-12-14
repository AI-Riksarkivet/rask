// The object page the reader is on, while the catalog answers its object missing or hidden: the shell's breadcrumb
// then links only the ancestors that exist (`ancestorReads`), as the page itself does. Set by the object page while
// it shows that state, and cleared when it leaves it.
import type { ObjectKind, Scope } from '#lib/scope.ts';

class MissingObject {
	current = $state.raw<{ scope: Scope; kind: ObjectKind; id: string } | null>(null);
}

export const missingObject = new MissingObject();

/** Marks the object missing while `missing` holds; an attachment-free effect body for the object pages. */
export function markMissing(
	scope: Scope,
	kind: ObjectKind,
	id: string,
	missing: boolean,
): (() => void) | undefined {
	if (!missing) return undefined;
	missingObject.current = { scope, kind, id };
	return () => {
		if (missingObject.current?.id === id) missingObject.current = null;
	};
}
