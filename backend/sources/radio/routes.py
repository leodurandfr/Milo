# backend/sources/radio/routes.py
"""
FastAPI routes for Radio audio source.

Provides REST API endpoints for:
- Playback: Play/stop stations
- Favorites: Manage favorite stations
- Custom stations: Create, update, delete custom stations
- Search: Search RadioBrowser API
- Images: Serve station artwork
"""
import logging
from contextlib import asynccontextmanager
from typing import Dict, Any, Optional

from fastapi import APIRouter, HTTPException, Query, File, UploadFile, Form, Depends, Request
from backend.api.route_helpers import CONTRACTED, api_error_handler, run_source_command
from backend.api.responses import RadioStationsResponse, StatusResponse, image_responses
from fastapi.responses import FileResponse, Response

from backend.api.source_dependency import make_source_dependency
from backend.sources.radio.genres import VALID_GENRES
from backend.sources.radio import radiofrance
from backend.sources.radio.data import ImageManager, RadioWriteFailed, StationRefused
from backend.sources.radio.source import RadioSource
from backend.sources.radio.models import (
    PlayStationRequest,
    FavoriteRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/radio",
    tags=["radio"],
    responses={404: {"description": "Not found"}},
)

set_source_provider, get_source = make_source_dependency("Radio")


def setup_radio_routes(source_provider) -> APIRouter:
    """Configure routes with source provider."""
    set_source_provider(source_provider)
    return router


@asynccontextmanager
async def _station_store(context: str):
    """The stores' two failures, each with the one answer it gets on every
    route: a change the station or the upload cannot take is the request's
    (400, its message the detail the user reads), a write the card refused is
    the unit's (500)."""
    try:
        yield
    except StationRefused as e:
        # The request's fault, already shown in the form: below error, which
        # would raise the banner on every screen.
        logger.warning("%s refused: %s", context, e)
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RadioWriteFailed as e:
        logger.error("%s: %s", context, e)
        raise HTTPException(status_code=500, detail=str(e)) from e


# === Playback Routes ===

@router.post("/play", response_model=StatusResponse, openapi_extra=CONTRACTED)
async def play_station(
    request: PlayStationRequest,
    source: RadioSource = Depends(get_source)
):
    """
    Play a radio station.

    Milo-Mac's (its manifest pins it); the frontend sends `play_station` through
    the one command transport, /api/audio/control/radio.

    Args:
        request: Request with station_id

    Returns:
        The success envelope; the station playing arrives as the next `source/state`.
    """
    await run_source_command(
        source, "play_station",
        {"station_id": request.station_id, "station": request.station},
        "Playback"
    )
    return {"status": "success"}


@router.post("/stop", response_model=StatusResponse, openapi_extra=CONTRACTED)
async def stop_playback(source: RadioSource = Depends(get_source)):
    """
    Stop current playback.

    Milo-Mac's (its manifest pins it); the frontend sends `stop` through the
    one command transport, /api/audio/control/radio.

    Returns:
        The success envelope
    """
    await run_source_command(source, "stop", {}, "Stop")
    return {"status": "success"}


# === Search Routes ===

@router.get("/stations", response_model=RadioStationsResponse, openapi_extra=CONTRACTED)
async def search_stations(
    query: str = Query("", description="Search term"),
    country: str = Query("", description="Country filter"),
    genre: str = Query("", description="Genre filter"),
    limit: int = Query(300, ge=1, le=1000, description="Max results"),
    favorites_only: bool = Query(False, description="Favorites only"),
    source: RadioSource = Depends(get_source)
) -> Dict[str, Any]:
    """
    Search radio stations.

    Args:
        query: Search term (station name or genre)
        country: Country filter
        genre: Genre filter
        limit: Max number of results
        favorites_only: If True, returns favorites only

    Returns:
        Dict with stations and total
    """
    async with api_error_handler("Search error", logger):
        if favorites_only:
            favorites = await source.station_data.get_favorites_with_metadata()

            if not favorites:
                return {"stations": [], "total": 0}

            # Filter if needed
            if query:
                query_lower = query.lower()
                favorites = [
                    s for s in favorites
                    if query_lower in s.get('name', '').lower() or query_lower in s.get('genre', '').lower()
                ]

            if country:
                country_lower = country.lower()
                favorites = [s for s in favorites if country_lower in s.get('country', '').lower()]

            if genre:
                genre_lower = genre.lower()
                favorites = [s for s in favorites if genre_lower in s.get('genre', '').lower()]

            enriched_stations = source.station_data.enrich_with_favorite_status(favorites[:limit])

            return {
                "stations": enriched_stations,
                "total": len(favorites)
            }

        else:
            result = await source.radio_api.search_stations(
                query=query,
                country=country,
                genre=genre,
                limit=limit
            )

            enriched_stations = source.station_data.enrich_with_favorite_status(result["stations"])

            response = {
                "stations": enriched_stations,
                "total": result["total"]
            }
            if result.get("api_error"):
                response["api_error"] = True
            return response


@router.get("/genres")
async def get_genres() -> Dict[str, Any]:
    """Return the genres a station's tags are matched against, for the search filter."""
    return {"status": "success", "genres": sorted(VALID_GENRES)}


@router.get("/countries")
async def get_countries(source: RadioSource = Depends(get_source)):
    """
    Get list of available countries from RadioBrowser API.

    Returns:
        List of countries with station counts
    """
    async with api_error_handler("Countries error", logger):
        return await source.radio_api.get_available_countries()


# === Favorites Routes ===

@router.post("/favorites")
async def add_favorite(
    request: FavoriteRequest,
    source: RadioSource = Depends(get_source)
) -> Dict[str, Any]:
    """
    Add station to favorites.

    Args:
        request: Request with station_id, and the station record when the caller
            already holds one (a bare id is resolved through RadioBrowser)

    Returns:
        Success envelope
    """
    async with api_error_handler("Add favorite error", logger):
        station = request.station
        if not station:
            station = await source.radio_api.get_station_by_id(request.station_id)
        if not station:
            logger.error("Station %s not found, cannot favorite it", request.station_id)
            raise HTTPException(status_code=404, detail=f"Station {request.station_id} not found")

        async with _station_store(f"Favorite {request.station_id}"):
            await source.station_data.add_favorite(request.station_id, station)

        return {"status": "success", "station_id": request.station_id}


@router.delete("/favorites/{station_id}")
async def remove_favorite(
    station_id: str,
    source: RadioSource = Depends(get_source)
) -> Dict[str, Any]:
    """
    Remove station from favorites.

    Args:
        station_id: Station UUID

    Returns:
        Success envelope
    """
    async with api_error_handler("Remove favorite error", logger):
        async with _station_store(f"Removal of favorite {station_id}"):
            await source.station_data.remove_favorite(station_id)

        return {"status": "success", "station_id": station_id}


@router.post("/favorites/modify-metadata")
async def modify_favorite_metadata(
    station_id: str = Form(...),
    name: str = Form(...),
    url: str = Form(...),
    country: str = Form(""),
    countrycode: str = Form(""),
    genre: str = Form(""),
    codec: str = Form(""),
    bitrate: int = Form(0),
    image: Optional[UploadFile] = File(None),
    remove_image: str = Form("false"),
    shazam_enabled: bool = Form(True),
    source: RadioSource = Depends(get_source)
) -> Dict[str, Any]:
    """
    Modify a station's metadata: a favorite's, or a station edited before
    (an edit outlives its favorite, and Réglages lists it).

    The path keeps its `favorites/` segment from when only a favorite could
    carry an edit; the web UI is its one caller.
    """
    async with api_error_handler("Modify favorite error", logger), _station_store(
        f"Edit of station {station_id}"
    ):
        image_filename = None
        should_remove_image = remove_image.lower() == "true"

        if image and image.filename:
            image_filename = await source.station_data.image_manager.validate_and_save_image(
                file_content=await image.read(),
                filename=image.filename
            )

        station = await source.station_data.modify_favorite_metadata(
            station_id=station_id,
            name=name,
            url=url,
            country=country,
            countrycode=countrycode,
            genre=genre,
            codec=codec,
            bitrate=bitrate,
            image_filename=image_filename if image_filename else ("" if should_remove_image else None),
            shazam_enabled=shazam_enabled
        )

        return {"status": "success", "station": station}


@router.post("/favorites/restore-metadata")
async def restore_favorite_metadata(
    station_id: str = Form(...),
    source: RadioSource = Depends(get_source)
) -> Dict[str, Any]:
    """
    Restore an edited station's original metadata, favorite or not.
    """
    async with api_error_handler("Restore favorite error", logger), _station_store(
        f"Restore of station {station_id}"
    ):
        await source.station_data.restore_favorite_metadata(
            station_id=station_id,
            radio_api=source.radio_api
        )
        return {"status": "success"}


# === Custom Stations Routes ===

@router.get("/custom")
async def get_custom_stations(source: RadioSource = Depends(get_source)) -> Dict[str, Dict[str, Any]]:
    """
    Get all custom stations (modified metadata and manually created).

    The two stores never share an id — an added station's edits are written
    into its own record — so this is a plain union.

    Returns:
        Dict of station_id → metadata
    """
    async with api_error_handler("Custom stations error", logger):
        return {
            **source.station_data.get_modified_metadata(),
            **source.station_data.get_manual_stations(),
        }


@router.post("/custom")
async def add_custom_station(
    name: str = Form(...),
    url: str = Form(...),
    country: str = Form(""),
    countrycode: str = Form(""),
    genre: str = Form(""),
    bitrate: int = Form(0),
    codec: str = Form(""),
    image: Optional[UploadFile] = File(None),
    shazam_enabled: bool = Form(True),
    source: RadioSource = Depends(get_source)
) -> Dict[str, Any]:
    """
    Add a custom station with optional image.

    Args:
        name: Station name
        url: Audio stream URL
        country: Country (optional)
        genre: Music genre (optional)
        bitrate: Bitrate in kbps (optional)
        codec: Audio codec (optional)
        image: Image file (optional, max 5MB)

    Returns:
        Created station with ID
    """
    async with api_error_handler("Add custom station error", logger), _station_store(
        "Added station"
    ):
        image_filename = ""

        if image and image.filename:
            image_filename = await source.station_data.image_manager.validate_and_save_image(
                file_content=await image.read(),
                filename=image.filename
            )

        station = await source.station_data.add_custom_station(
            name=name,
            url=url,
            country=country,
            countrycode=countrycode,
            genre=genre,
            image_filename=image_filename,
            bitrate=bitrate,
            codec=codec,
            shazam_enabled=shazam_enabled
        )

        return {"status": "success", "station": station}


@router.delete("/custom/{station_id}")
async def remove_custom_station(
    station_id: str,
    source: RadioSource = Depends(get_source)
) -> Dict[str, Any]:
    """
    Remove a custom station.

    Args:
        station_id: Custom station ID

    Returns:
        Operation result
    """
    async with api_error_handler("Remove custom station error", logger), _station_store(
        f"Removal of added station {station_id}"
    ):
        await source.station_data.remove_custom_station(station_id)
        return {"status": "success", "message": "Custom station removed"}


# === Image Routes ===

@router.get(
    "/images/{filename}", response_class=Response,
    responses=image_responses("image/jpeg", "image/png", "image/webp", "image/gif"),
    openapi_extra=CONTRACTED,
)
async def get_station_image(
    request: Request,
    filename: str,
    size: Optional[int] = Query(
        None, ge=1, le=4096,
        description="Width the caller draws the image at, in device pixels: a smaller "
                    "WebP rendition when one covers it (browsers only)",
    ),
    source: RadioSource = Depends(get_source)
) -> Response:
    """
    Serve a radio station image, in a format the caller can actually display.

    Station images are stored as WebP because that is much the smallest, and the
    web UI reads WebP. **iOS does not.** `ArtworkRepresentation(data:)` accepts
    WebP bytes without complaining and then draws nothing — so a station whose
    logo reached the Lock Screen through this route showed an empty square, and
    kept showing one until a track was recognised and its cover came from
    somewhere else. Measured 2026-09-19: `réseau servi : HTTP 200, 5526 o format
    WEBP depuis /api/radio/images/6239161eaee1.webp`, followed by nothing on
    screen.

    So the format is negotiated rather than fixed. Browsers announce
    `image/webp` in `Accept` and keep the small file; anything that does not —
    `URLSession` sends `*/*` — gets a JPEG rendition instead. That fixes every
    non-browser caller at once, without any of them having to know, and without
    a second URL to keep in step on three clients.
    """
    async with api_error_handler("Image error", logger):
        image_path = source.station_data.image_manager.get_image_path(filename)

        if not image_path or not image_path.exists():
            # Not a failure: a client still holding the URL of an image an edit
            # deleted (a widget's timeline, a browser cache) asks for it after.
            logger.debug("Image not found: %s", filename)
            raise HTTPException(status_code=404, detail="Image not found")

        ext = image_path.suffix.lower()
        media_type_map = {
            '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg',
            '.png': 'image/png',
            '.webp': 'image/webp',
            '.gif': 'image/gif'
        }
        media_type = media_type_map.get(ext, 'application/octet-stream')

        headers = {
            # `Vary` is not decoration here: without it a shared cache would
            # hand the browser's WebP to the phone, which is the whole bug back
            # again, one layer further away.
            "Vary": "Accept",
            "Cache-Control": "public, max-age=31536000",
            "Content-Disposition": f"inline; filename={filename}",
        }

        accepts_webp = "image/webp" in request.headers.get("accept", "")

        # A grid's thumbnail. WebP callers only: the JPEG path below is the
        # apps', which ask for no size and get the whole image as before.
        thumbnail_size = ImageManager.thumbnail_size(size) if size else None
        if media_type == "image/webp" and accepts_webp and thumbnail_size:
            try:
                thumbnail = await source.station_data.image_manager.as_thumbnail(filename, thumbnail_size)
            except Exception as e:
                logger.warning("Thumbnail raised for %s: %s", filename, e)
                thumbnail = None
            if thumbnail:
                return Response(content=thumbnail, media_type="image/webp", headers=headers)

        if media_type == "image/webp" and not accepts_webp:
            # Broad on purpose. This is a fallback path, and its whole value is
            # that it cannot make things worse than not having it: whatever PIL,
            # the filesystem or a future refactor throws, an image route has no
            # business answering 500 when it is holding a perfectly good file.
            # Serving the WebP leaves the caller exactly where it was, and the
            # iOS side now refuses undisplayable bytes instead of caching them,
            # so the failure stays visible rather than sticking to that station.
            try:
                jpeg = await source.station_data.image_manager.as_jpeg(filename)
            except Exception as e:
                logger.warning("JPEG rendition raised for %s: %s", filename, e)
                jpeg = None

            if jpeg:
                return Response(content=jpeg, media_type="image/jpeg", headers=headers)
            logger.warning("JPEG rendition failed, serving WebP: %s", filename)

        return FileResponse(path=str(image_path), media_type=media_type, headers=headers)


# `nosniff` + a CSP that runs nothing: the bytes come from a host the directory
# named, and are served from Milō's own origin. An `<img>` never executes them,
# but a tab opened on this URL would. No CORS header: the frontend is
# same-origin and Milo-Mac and Milo-iOS are native, so a foreign page has no
# business reading what the proxy fetched.
_FAVICON_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    # The same URL answers WebP to a browser and JPEG to iOS.
    "Vary": "Accept",
}


@router.get(
    "/favicon", response_class=Response,
    responses={
        **image_responses("image/webp", "image/jpeg"),
        204: {"description": "No usable logo: draw the station's own avatar."},
    },
    openapi_extra=CONTRACTED,
)
async def get_favicon_proxy(
    request: Request,
    url: str = Query(..., description="External station logo URL"),
    source: RadioSource = Depends(get_source),
) -> Response:
    """
    A station's external logo, checked, squared and cached (see `logos.py`).

    204 when there is no usable logo: every client then draws the station's
    generated avatar. Milo-Mac and the session artwork Milo-iOS reads call this
    route too — its path and `?url=` are pinned by their manifests.
    """
    logo = await source.logos.get(url, request.headers.get("accept", ""))
    if logo is None:
        return Response(status_code=204, headers=_FAVICON_HEADERS)
    content, media_type = logo
    return Response(
        content=content,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400", **_FAVICON_HEADERS},
    )



@router.get(
    "/covers/{cover}", response_class=Response,
    responses={
        **image_responses("image/webp", "image/jpeg"),
        404: {"description": "Not a cover id, or no usable image behind it."},
    },
)
async def get_track_cover(
    request: Request,
    cover: str,
    source: RadioSource = Depends(get_source),
) -> Response:
    """
    A Radio France song's cover, from Milō's cache (see `radiofrance.COVER_ROUTE`).

    WebP to a caller that names it, JPEG to the rest: the iPhone's Lock Screen
    draws no WebP, and Radio France serves nothing else. The URL fetched is
    built from the id, never taken from the caller.
    """
    url = radiofrance.cover_source(cover)
    image = await source.covers.get(url, request.headers.get("accept", "")) if url else None
    if image is None:
        return Response(status_code=404, headers=_FAVICON_HEADERS)
    content, media_type = image
    return Response(
        content=content,
        media_type=media_type,
        # A cover id names one image for good.
        headers={"Cache-Control": "public, max-age=2592000", **_FAVICON_HEADERS},
    )
