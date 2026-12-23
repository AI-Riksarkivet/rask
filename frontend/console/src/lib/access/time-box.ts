import { formatZoned } from '@ui-kit/core/utils';
import type { components } from '#lib/api/generated/catalog.ts';

// Reads a time-boxed grant's window from its condition, by the types the model gives the condition's
// parameters: the `duration` is how long it lasts, and the `timestamp` other than `current_time` is when it
// opened.

/** `{condition: {parameter: type}}`, as the model serves it. */
export type ModelConditions = Record<string, Record<string, string>>;

const UNIT_MS: Record<string, number> = { h: 3_600_000, m: 60_000, s: 1_000, ms: 1 };

/** Milliseconds in a Go duration (`1h`, `90m`, `1h30m`, `1.5h`), or `null` for text that is not one. */
export function durationMs(text: string): number | null {
	const parts = [...text.matchAll(/(\d+(?:\.\d+)?)(ms|h|m|s)/g)];
	if (parts.length === 0 || parts.map((p) => p[0]).join('') !== text) return null;
	return parts.reduce(
		(sum, [, amount, unit]) => sum + Number(amount) * (UNIT_MS[unit ?? ''] ?? 0),
		0,
	);
}

const parameterOf = (params: Record<string, string>, type: string): string | undefined =>
	Object.entries(params).find(([name, t]) => t === type && name !== 'current_time')?.[0];

type Condition = components['schemas']['TupleCondition'] | null | undefined;

/** How long a condition lets its grant last, and when that ends where the grant says when it began. */
function windowOf(
	condition: Condition,
	conditions: ModelConditions,
): { duration: string; endsAt: number | null } | null {
	if (!condition) return null;
	const params = conditions[condition.name];
	if (!params) return null;
	const spanParam = parameterOf(params, 'duration');
	const duration = spanParam === undefined ? undefined : condition.context?.[spanParam];
	if (typeof duration !== 'string') return null;
	const startParam = parameterOf(params, 'timestamp');
	const start = startParam === undefined ? undefined : condition.context?.[startParam];
	const opened = typeof start === 'string' ? Date.parse(start) : Number.NaN;
	const ms = durationMs(duration);
	return { duration, endsAt: Number.isNaN(opened) || ms === null ? null : opened + ms };
}

/** When a time-boxed grant ends, or `null` when it is permanent or does not say. */
export function endOf(condition: Condition, conditions: ModelConditions): string | null {
	const endsAt = windowOf(condition, conditions)?.endsAt ?? null;
	return endsAt === null ? null : new Date(endsAt).toISOString();
}

/** A condition's window in words ("for 1h, until 2026-11-11 21:30:26 UTC+01:00"), or `null` when the grant is
 *  permanent or its condition takes no duration. */
export function timeBoxLabel(condition: Condition, conditions: ModelConditions): string | null {
	const window = windowOf(condition, conditions);
	if (window === null) return null;
	const { duration, endsAt } = window;
	return endsAt === null ? `for ${duration}` : `for ${duration}, until ${formatZoned(endsAt)}`;
}
