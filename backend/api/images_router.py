"""
Authenticated FastAPI router for Unleash-Agent Image Generation.

Security:
- `GET /api/images/config`, `GET /api/images/`, `GET /api/images/{filename}`, and
  `GET /api/images/jobs/{job_id}` allow direct localhost OR paired mobile auth.
- `POST /api/images/config` and `DELETE /api/images/{filename}` are strictly localhost-only.
- Raw cloud API keys are NEVER returned by any endpoint.
- Filenames are strictly validated to stay inside `backend/data/generated_images/`.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from backend.core.image_gen import (
    delete_generated_image,
    generate_image,
    get_image_job_status,
    get_provider_availability,
    list_generated_images,
    load_image_gen_config,
    resolve_safe_image_path,
    save_image_gen_config,
)

router = APIRouter(prefix="/api/images", tags=["Image Generation"])


def _is_direct_localhost(request: Request) -> bool:
    try:
        host = request.client.host if request.client else ""
        if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            return False
        if (
            request.headers.get("X-Forwarded-For")
            or request.headers.get("Tailscale-User-Login")
            or request.headers.get("Tailscale-Headers-Info")
        ):
            return False
        return True
    except Exception:
        return False


def _require_localhost_or_mobile(request: Request, token: Optional[str] = None, device_id: Optional[str] = None) -> None:
    if _is_direct_localhost(request):
        return
    from backend.api.mobile_router import require_mobile_auth
    require_mobile_auth(request, token=token, device_id=device_id)


def _require_strict_localhost(request: Request) -> None:
    if not _is_direct_localhost(request):
        raise HTTPException(status_code=403, detail="This endpoint is strictly localhost-only.")


class ImageGenConfigRequest(BaseModel):
    provider: Optional[str] = None
    gemini_model: Optional[str] = None
    openai_model: Optional[str] = None
    comfyui_url: Optional[str] = None
    a1111_url: Optional[str] = None
    timeout_sec: Optional[int] = None
    async_local: Optional[bool] = None


class GenerateImageRequest(BaseModel):
    prompt: str
    aspect_ratio: str = "1:1"
    reference_images: Optional[list] = None
    provider: Optional[str] = None
    model_name: Optional[str] = None


@router.get("/config")
def get_config(request: Request, token: Optional[str] = Query(default=None), device_id: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    _require_localhost_or_mobile(request, token=token, device_id=device_id)
    cfg = load_image_gen_config()
    return {"config": cfg, "providers": get_provider_availability(cfg)}


@router.post("/config")
def update_config(request: Request, req: ImageGenConfigRequest) -> Dict[str, Any]:
    _require_strict_localhost(request)
    try:
        updated = save_image_gen_config(req.model_dump(exclude_none=True))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"status": "ok", "config": updated, "providers": get_provider_availability(updated)}


@router.post("/generate")
def generate_endpoint(
    request: Request,
    req: GenerateImageRequest,
    token: Optional[str] = Query(default=None),
    device_id: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    _require_localhost_or_mobile(request, token=token, device_id=device_id)
    res = generate_image(
        prompt=req.prompt,
        aspect_ratio=req.aspect_ratio,
        reference_images=req.reference_images,
        provider=req.provider,
        model_name=req.model_name,
    )
    if res.get("status") == "error":
        raise HTTPException(status_code=502, detail=res.get("error") or "Image generation failed.")
    if res.get("status") == "not_configured":
        raise HTTPException(status_code=503, detail=res.get("error") or "No image provider configured.")
    return res


@router.get("/jobs/{job_id}")
def get_job(
    job_id: str,
    request: Request,
    token: Optional[str] = Query(default=None),
    device_id: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    _require_localhost_or_mobile(request, token=token, device_id=device_id)
    status = get_image_job_status(job_id)
    if status.get("status") == "error":
        raise HTTPException(status_code=404, detail=status.get("error"))
    return status


@router.get("/")
def list_images(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    token: Optional[str] = Query(default=None),
    device_id: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    _require_localhost_or_mobile(request, token=token, device_id=device_id)
    return {"images": list_generated_images(limit=limit)}


@router.get("/{filename}")
def serve_image(
    filename: str,
    request: Request,
    token: Optional[str] = Query(default=None),
    device_id: Optional[str] = Query(default=None),
):
    _require_localhost_or_mobile(request, token=token, device_id=device_id)
    path = resolve_safe_image_path(filename)
    if path is None:
        raise HTTPException(status_code=400, detail="Invalid image filename.")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Image not found.")
    return FileResponse(str(path), media_type="image/png")


@router.delete("/{filename}")
def delete_image(filename: str, request: Request) -> Dict[str, Any]:
    _require_strict_localhost(request)
    if resolve_safe_image_path(filename) is None:
        raise HTTPException(status_code=400, detail="Invalid image filename.")
    if not delete_generated_image(filename):
        raise HTTPException(status_code=404, detail="Image not found.")
    return {"status": "deleted", "filename": filename}
