/** The workbench's panels by id, and how the first visit arranges them. */
import type { LayoutConfig } from '@ui-kit/core/dock';

/** In the order the dock's menu lists them. A stored layout names a panel by its id, so an id never changes. */
export const PANEL_IDS = ['rows', 'versions', 'lineage', 'tables', 'events'] as const;

export type PanelId = (typeof PANEL_IDS)[number];

/** One table from three sides. The other panels are closed. */
export function defaultLayout(): LayoutConfig {
	return {
		root: {
			direction: 'horizontal',
			views: [
				{ tabs: ['rows'], activeTabIndex: 0 },
				{
					direction: 'vertical',
					views: [
						{ tabs: ['versions'], activeTabIndex: 0 },
						{ tabs: ['lineage'], activeTabIndex: 0 },
					],
					splitPoints: [0.55],
				},
			],
			splitPoints: [0.55],
		},
	};
}
