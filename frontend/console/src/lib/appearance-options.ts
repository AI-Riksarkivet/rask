import type { AppearanceOptions } from '@ui-kit/core/appearance';

// Read by two callers that must agree: the Vite plugin bakes it into the boot script that paints before the
// app runs, and the root layout starts the store with it.
export const APPEARANCE: AppearanceOptions = {
	storageKey: 'rask-console-appearance',
	defaults: { theme: 'ink', mode: 'dark' },
};
