// frontend/tests/pure/stationImageUrl.test.js
/**
 * A station image drawn small asks the backend for its size: an uploaded image
 * is stored at 1024 px, and a grid card decoding it on the kiosk paid ~16 times
 * the pixels it shows. External logos go through the proxy untouched.
 */
import { describe, it, expect, afterEach, vi } from 'vitest';
import { getStationImageUrl, getFaviconUrl } from '@/utils/faviconUrl';

describe('getStationImageUrl', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('asks an uploaded image for the device pixels it is drawn at', () => {
    vi.stubGlobal('devicePixelRatio', 1.25);
    expect(getStationImageUrl('/api/radio/images/abc.webp', 200)).toBe('/api/radio/images/abc.webp?size=250');
  });

  it('leaves an external logo to the proxy as it was', () => {
    const logo = 'https://example.org/logo.png';
    expect(getStationImageUrl(logo, 200)).toBe(getFaviconUrl(logo));
  });

  it('draws nothing for no image', () => {
    expect(getStationImageUrl('', 200)).toBe('');
  });
});
