/**
 * What Home summarises, read off the doors every reader already calls: the tables the catalog lists for
 * the caller, counted per project. The latest commits are the catalog's commit feed, read as commits by
 * `#lib/api/commit-feed.ts`. Both are the caller's own view, governed by the doors, so two readers see
 * two different Homes.
 */

/** One project's tables; `project` is null for the tables in no project (the estate's own warehouse). */
export type ProjectTables = { project: string | null; total: number };

/** The caller's tables counted per project, projects by name and the projectless row last. */
export function tablesByProject(
	tables: readonly string[],
	projectOf: (id: string) => string | null,
): ProjectTables[] {
	const rows = new Map<string | null, ProjectTables>();
	for (const table of tables) {
		const project = projectOf(table);
		const row = rows.get(project) ?? { project, total: 0 };
		row.total += 1;
		rows.set(project, row);
	}
	return [...rows.values()].sort((a, b) =>
		a.project === null ? 1 : b.project === null ? -1 : a.project.localeCompare(b.project),
	);
}
