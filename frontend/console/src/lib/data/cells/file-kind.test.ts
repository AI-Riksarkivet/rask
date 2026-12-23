import { describe, expect, it } from 'vitest';
import { kindOf } from './file-kind.ts';

/** One byte to a character. */
const bytes = (text: string): Uint8Array => Uint8Array.from(text, (char) => char.charCodeAt(0));

describe('kindOf', () => {
	it.each([
		['PNG picture', 'image/png', '\x89PNG\r\n\x1a\n'],
		['JPEG picture', 'image/jpeg', '\xff\xd8\xff\xe0'],
		['GIF picture', 'image/gif', 'GIF89a'],
		['WebP picture', 'image/webp', 'RIFF\0\0\0\0WEBPVP8 '],
		['AVIF picture', 'image/avif', '\0\0\0\x20ftypavif'],
		['BMP picture', 'image/bmp', 'BM\x10\0\0\0\0\0\0\0'],
		['M4A sound', 'audio/mp4', '\0\0\0\x20ftypM4A '],
		['MP3 sound', 'audio/mpeg', 'ID3\x04'],
		['MP3 sound', 'audio/mpeg', '\xff\xfb\x90'],
		['WAV sound', 'audio/wav', 'RIFF\0\0\0\0WAVEfmt '],
		['FLAC sound', 'audio/flac', 'fLaC'],
		['Ogg sound', 'audio/ogg', 'OggS'],
		['MP4 film', 'video/mp4', '\0\0\0\x20ftypisom'],
		['WebM film', 'video/webm', '\x1a\x45\xdf\xa3\x9f\x42\x82\x84webm'],
	])('knows a %s by its first bytes', (name, mime, start) => {
		expect(kindOf(bytes(start))).toMatchObject({ name, mime });
	});

	it.each([
		['HEIC picture', '\0\0\0\x20ftypheic'],
		['TIFF picture', 'II*\0'],
		['PDF document', '%PDF-1.7'],
		// The browser would run either as a page of the console's.
		['File', '<svg xmlns="http://www.w3.org/2000/svg">'],
		['File', '<!doctype html>'],
		// Matroska, which begins as WebM does.
		['File', '\x1a\x45\xdf\xa3\x9f\x42\x82\x88matroska'],
		['File', 'BM is how this text begins'],
	])('gives a browser no %s to show', (name, start) => {
		expect(kindOf(bytes(start))).toMatchObject({
			name,
			shows: null,
			mime: 'application/octet-stream',
		});
	});
});
