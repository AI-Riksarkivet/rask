// #lib/api/lineage — the typed browser client for the lineage plane (`/api/lineage` through the Gateway).
//
// It covers what the console reads from lineage: the DLQ admin pair. One client, parameterised by a
// transport that carries the base path and the person's bearer. The commit feed is the catalog's
// (`#lib/api/commit-feed.ts`).
//
// `requestJSON` keeps the status, since 401 ("sign in") ≠ 403 (rung denial) ≠ 0 (offline) must render
// differently.
import type { ApiResult } from '../client';
import type { DlqBacklog, DlqReplayResponse } from './types';

const enc = encodeURIComponent;

export interface LineageClient {
	/** #83 DLQ ops — the transactional-outbox backlog (admin). Status-aware: a 401 on a governed stack
	 *  must read differently from an empty backlog. */
	fetchDlq: (limit?: number) => Promise<ApiResult<DlqBacklog>>;
	/** Replay one staged event, as the signed-in person. Writer-gated at the lineage service
	 *  (can_write_data on outputs). */
	replayDlq: (runId: string) => Promise<ApiResult<DlqReplayResponse>>;
}

/** The JSON verb the client needs, already bound to the lineage base: paths are lineage's own. */
export interface LineageTransport {
	requestJSON: <T = unknown>(path: string, init?: RequestInit) => Promise<ApiResult<T>>;
}

/** Bind the lineage client to a transport, so every path, query string and encoding below stays
 *  single-sourced. */
export function createLineageClient({ requestJSON }: LineageTransport): LineageClient {
	return {
		fetchDlq: (limit = 100) => requestJSON<DlqBacklog>(`admin/dlq?limit=${limit}`),
		replayDlq: (runId) =>
			requestJSON<DlqReplayResponse>(`admin/dlq/${enc(runId)}/replay`, { method: 'POST' }),
	};
}
