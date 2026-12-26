import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { query } from '#lib/reads.svelte.ts';

type Wire = components['schemas'];

const PAGE = 200;

const ProjectCommitSchema = mirrors<Wire['CommitOfProject']>()(
	v.object({
		table: v.string(),
		uuid: v.string(),
		version: v.number(),
		/** Absent for the table's main line. */
		branch: v.optional(v.nullable(v.string())),
		operation: v.string(),
		author: v.optional(v.nullable(v.string())),
		committed_at: v.string(),
	}),
);
export type ProjectCommit = v.InferOutput<typeof ProjectCommitSchema>;

const ProjectCommitsSchema = mirrors<Wire['ProjectCommits']>()(
	v.object({
		commits: v.array(ProjectCommitSchema),
		/** Whether nothing was left out because the reader may not see its table. Always false for somebody who sees only
		 *  part of the project. */
		complete: v.boolean(),
		page_token: v.optional(v.nullable(v.string())),
	}),
);
export type ProjectCommitsPage = v.InferOutput<typeof ProjectCommitsSchema>;

/** The catalog may answer an empty page with more behind it, to a reader who may see few of the tables. This many are read
 *  on before an empty page is given. */
const READ_ON = 5;

/** A page of the commits to a project's tables, newest first. The first without a `token`, and each further one with the
 *  `page_token` of the page before it. */
export const fetchProjectCommits = query(
	v.object({ project: v.string(), token: v.nullable(v.string()) }),
	async ({ project, token }): Promise<ApiResult<ProjectCommitsPage>> => {
		let from = token;
		let complete = true;
		for (let asked = 1; ; asked += 1) {
			const after = from ? `&page_token=${encodeURIComponent(from)}` : '';
			const answer = parsed(
				await catalogJSON(
					`/management/v1/projects/${encodeURIComponent(project)}/commits?limit=${PAGE}${after}`,
				),
				ProjectCommitsSchema,
			);
			if (!answer.ok) return answer;
			complete &&= answer.data.complete;
			from = answer.data.page_token ?? null;
			if (answer.data.commits.length > 0 || !from || asked === READ_ON)
				return { ok: true, data: { ...answer.data, complete } };
		}
	},
);
