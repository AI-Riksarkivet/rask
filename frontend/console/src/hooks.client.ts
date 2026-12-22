import { makeClientErrorHandler } from '#lib/api/observability.ts';

export const handleError = makeClientErrorHandler('console');
