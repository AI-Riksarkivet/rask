import { describe, expect, it } from 'vitest';

import {
	leafSegment,
	namespacePrefix,
	parentNamespace,
	parentNamespaceOrNull,
	warehouseOf,
} from './identifiers';

describe('parentNamespace', () => {
	it('takes every segment but the last, matching the backend', () => {
		expect(parentNamespace('bronze$pages')).toBe('bronze');
	});

	it('treats a bare name as its own root — the REGISTRY rule, which the backend does NOT share', () => {
		expect(parentNamespace('pages')).toBe('pages');
		expect(parentNamespaceOrNull('pages')).toBeNull();
	});

	it('keeps the WHOLE nested namespace, not just its first segment', () => {
		// Splitting on the first delimiter would name `acme`, an object with other grants.
		expect(parentNamespace('acme$bronze$pages')).toBe('acme$bronze');
	});

	it.each([
		['a$b$c$t', 'a$b$c'],
		['a$b$c$d$t', 'a$b$c$d'],
		['a$b$c$d$e$f$t', 'a$b$c$d$e$f'],
	])('holds at depth: %s -> %s', (id, expected) => {
		expect(parentNamespace(id)).toBe(expected);
	});
});

describe('leafSegment', () => {
	it('is the object own name, without its ancestors', () => {
		expect(leafSegment('acme$bronze$pages')).toBe('pages');
		expect(leafSegment('pages')).toBe('pages');
	});
});

describe('namespacePrefix', () => {
	it('keeps the trailing delimiter, and is empty at the root', () => {
		expect(namespacePrefix('acme$bronze$pages')).toBe('acme$bronze$');
		expect(namespacePrefix('pages')).toBe('');
	});
});

describe('warehouseOf', () => {
	it('is the first segment of any id, the catalog warehouse_of', () => {
		expect(warehouseOf('acme-wh$bronze$pages')).toBe('acme-wh');
		expect(warehouseOf('acme-wh$bronze$raw$pages')).toBe('acme-wh');
		expect(warehouseOf('lance_catalog$provenance')).toBe('lance_catalog');
	});

	it('answers a one-segment id itself: that id is a warehouse', () => {
		expect(warehouseOf('acme-wh')).toBe('acme-wh');
	});
});

describe('parentNamespaceOrNull', () => {
	it('matches the backend exactly: a parent when there is one, null when there is not', () => {
		expect(parentNamespaceOrNull('acme$bronze$pages')).toBe('acme$bronze');
		expect(parentNamespaceOrNull('bronze$pages')).toBe('bronze');
		expect(parentNamespaceOrNull('pages')).toBeNull();
	});
});
