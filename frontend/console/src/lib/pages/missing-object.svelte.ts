// The object whose page is open while the reader cannot see it. The breadcrumb then links only the ancestors that the
// reader can see.
import type { ObjectKind, Scope } from '#lib/scope.ts';

class MissingObject {
	current = $state.raw<{ scope: Scope; kind: ObjectKind; id: string } | null>(null);
}

export const missingObject = new MissingObject();

/** The body of an object page's effect; what it returns clears the mark again. */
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
