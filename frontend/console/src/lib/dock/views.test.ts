import { describe, expect, it } from 'vitest';
import type { LayoutConfig } from '@ui-kit/core/dock';
import { memoryStorage } from './memory-storage.ts';
import { defaultLayout } from './panels.ts';
import { openWorkbenchStore, viewsOf } from './store.ts';
import { DockViews } from './views.svelte.ts';

const tablesOnly: LayoutConfig = { root: { tabs: ['tables'], activeTabIndex: 0 } };

/** `live.layout` stands in for the layout on screen. */
async function viewsOver(storage: Storage) {
	const store = await openWorkbenchStore(null, () => storage);
	const live: { layout: LayoutConfig } = { layout: defaultLayout() };
	const views = new DockViews(viewsOf(store), () => live.layout);
	await views.refresh();
	return { views, live };
}

describe('the named views', () => {
	it('refuses every write while the stored views cannot be read', async () => {
		const stored = JSON.stringify({ views: 'not a list' });
		const storage = memoryStorage({ 'rask-workbench:local': stored });
		const { views } = await viewsOver(storage);
		expect(views.phase).toBe('unreadable');

		expect(await views.saveAs('X')).toBe(false);
		expect(await views.rename('a', 'Y')).toBe(false);
		expect(await views.remove('a')).toBe(false);
		expect(views.lastError).toMatch(/refused/);
		expect(storage.getItem('rask-workbench:local')).toBe(stored);
	});

	it('marks the active view modified when the dock moves away from it, and clears it on the way back', async () => {
		const { views, live } = await viewsOver(memoryStorage());
		expect(await views.saveAs('Both')).toBe(true);
		expect(views.dirty).toBe(false);

		live.layout = tablesOnly;
		views.touch();
		expect(views.dirty).toBe(true);

		live.layout = defaultLayout();
		views.touch();
		expect(views.dirty).toBe(false);
	});

	it('takes the saved arrangement as the new baseline', async () => {
		const { views, live } = await viewsOver(memoryStorage());
		await views.saveAs('Both');
		live.layout = tablesOnly;
		views.touch();
		expect(await views.save()).toBe(true);
		expect(views.dirty).toBe(false);
		expect(views.select(views.activeId ?? '')).toEqual({ status: 'ok', layout: tablesOnly });
	});

	it('deleting the active view leaves no view active', async () => {
		const { views } = await viewsOver(memoryStorage());
		await views.saveAs('Both');
		const id = views.activeId ?? '';
		expect(await views.remove(id)).toBe(true);
		expect(views.activeId).toBeNull();
		expect(views.views).toEqual([]);
	});
});
