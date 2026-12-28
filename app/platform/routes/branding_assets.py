"""Public branding assets: the generated stylesheet and uploaded logos and favicon (FINAL, 1.2.0).

Both routes are public because the sign-in page needs them. Neither reveals anything that
is not already shown on that page.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from app.platform.services import branding as brand

router = APIRouter()

LONG_CACHE = "public, max-age=31536000, immutable"
# An SVG opened directly (not through <img>) runs its scripts as a document of this origin.
# sandbox (no allow-scripts) blocks them and gives the document an opaque origin; default-src
# 'none' stops it loading anything. Inline styles are allowed because SVG artwork uses them.
SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"


@router.get("/branding.css")
def branding_css(request: Request) -> Response:
    """The stylesheet generated from the saved branding; cached for a year when ?v= matches."""
    current = brand.for_request(request)
    cache = LONG_CACHE if request.query_params.get("v") == current.version else "no-cache"
    return Response(
        content=brand.stylesheet(current),
        media_type="text/css; charset=utf-8",
        headers={"Cache-Control": cache, "X-Content-Type-Options": "nosniff"},
    )


@router.get("/branding/files/{name}")
def branding_file(request: Request, name: str) -> Response:
    """A stored branding file, only if the saved branding uses it. Names change whenever files change."""
    if not brand.FILE_NAME_RE.fullmatch(name):
        raise HTTPException(404, "Not found")
    current = brand.for_request(request)
    path = brand.file_path(request.app.state.settings, name)
    if name not in current.stored_files() or path is None:
        raise HTTPException(404, "Not found")
    ext = name.rsplit(".", 1)[1]
    headers = {"Cache-Control": LONG_CACHE, "X-Content-Type-Options": "nosniff"}
    if ext == "svg":
        headers["Content-Security-Policy"] = SVG_CSP
    try:
        content = path.read_bytes()
    except OSError:  # replaced and pruned between the check above and this read (2.12.0)
        raise HTTPException(404, "Not found") from None
    return Response(content=content, media_type=brand.CONTENT_TYPES[ext], headers=headers)
