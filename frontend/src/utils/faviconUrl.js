/**
 * Resolves a station favicon URL for display.
 *
 * - Empty input → empty string (caller is expected to render a fallback).
 * - Anything served by this origin (a root-relative path) → returned as-is.
 * - External URLs → routed through `/api/radio/favicon?url=...` so the backend
 *   proxy can spoof browser-like request headers and bypass WAF rules that
 *   reject bare User-Agent fetches.
 *
 * The passthrough is any leading `/`, not the `/api/radio/images/` prefix alone:
 * the proxy takes a URL to *fetch*, and a root-relative path is already served
 * by this unit — handing it over produces a request the backend cannot resolve,
 * whatever the path. Nothing changes for the app (the only same-origin favicon
 * the backend writes is a custom station's `/api/radio/images/…` upload); what
 * it buys is that any locally served image resolves through the same path a
 * custom upload does, which is how the gallery shows that branch.
 *
 * Spelled exactly as the backend spells a session's logo
 * (sources/radio/source.py::_resolved_favicon, `quote(url, safe='')`), which
 * escapes the `!'()*` encodeURIComponent leaves alone: the radio player names
 * one logo by both spellings — its intro builds it here, the record after it
 * comes from the wire — and two spellings are two cache entries, fetched twice
 * and faded into each other.
 */
export function getFaviconUrl(faviconUrl) {
  if (!faviconUrl) return '';
  if (faviconUrl.startsWith('/')) return faviconUrl;
  const encoded = encodeURIComponent(faviconUrl)
    .replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`);
  return `/api/radio/favicon?url=${encoded}`;
}

// The width, in CSS px, a station image is drawn at, at most, by the views that
// draw it small: the favorites grid's card and a list row's logo.
export const STATION_IMAGE_CSS_PX = { grid: 200, row: 64 };

/**
 * `getFaviconUrl`, asking an uploaded station image (`/api/radio/images/…`) for
 * the size it is drawn at: the backend serves a WebP rendition no larger than
 * needed instead of the stored 1024 px original, whose decode cost the kiosk
 * ~16 times the pixels a grid card shows. External logos go through the proxy
 * unchanged. The player, which draws the image large, keeps getFaviconUrl:
 * it fetches the whole image itself rather than reusing the grid's rendition,
 * a few KB from this unit, accepted for a grid that decodes 16 times less.
 *
 * @param {string} faviconUrl
 * @param {number} cssPx - The width the caller draws it at, in CSS px
 */
export function getStationImageUrl(faviconUrl, cssPx) {
  const url = getFaviconUrl(faviconUrl);
  if (!url.startsWith('/api/radio/images/')) return url;
  const dpr = typeof window === 'undefined' ? 1 : window.devicePixelRatio || 1;
  return `${url}?size=${Math.ceil(cssPx * dpr)}`;
}
