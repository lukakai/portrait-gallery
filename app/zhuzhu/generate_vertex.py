"""Vertex AI Gemini Nano Banana 3 image generation provider using Google ADC."""
from __future__ import annotations

import base64
import io
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

import requests
from PIL import Image, ImageOps

from core import get_image_model, save_image, update_metadata

DEFAULT_VERTEX_MODEL = "gemini-nano-banana-3"
DEFAULT_VERTEX_LOCATION = "global"
DEFAULT_VERTEX_IMAGE_SIZE = "2K"
VALID_IMAGE_SIZES = ("1K", "2K", "4K")
_TOKEN_CACHE: dict[str, object] = {"token": "", "expires_at": 0.0, "adc_path": ""}


class VertexImageError(RuntimeError):
    pass


def _adc_path() -> Path:
    env_path = str(os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".config" / "gcloud" / "application_default_credentials.json"


def _load_adc_json() -> dict:
    path = _adc_path()
    if not path.is_file():
        raise VertexImageError(
            f"未找到 Google ADC 凭证文件（{path}）；请先运行 gcloud auth application-default login。"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise VertexImageError(f"无法读取 Google ADC 凭证文件（{path}）：{exc}") from exc
    if not isinstance(data, dict):
        raise VertexImageError(f"Google ADC 凭证格式无效：{path}")
    return data


def effective_project_id(override: str = "") -> str:
    value = str(
        override
        or os.getenv("VERTEX_PROJECT_ID")
        or get_image_model("vertex_project_id", "")
    ).strip()
    if value:
        return value
    try:
        adc = _load_adc_json()
        quota_proj = str(adc.get("quota_project_id") or "").strip()
        if quota_proj:
            return quota_proj
    except VertexImageError:
        pass
    raise VertexImageError("请配置 vertex_project_id（例如 project-cdee42a3-a492-440c-854）。")


def effective_model(override: str = "") -> str:
    value = str(
        override
        or os.getenv("VERTEX_IMAGE_MODEL")
        or get_image_model("vertex_image_model", DEFAULT_VERTEX_MODEL)
    ).strip()
    return value or DEFAULT_VERTEX_MODEL


def effective_image_size(override: str = "") -> str:
    value = str(
        override
        or os.getenv("VERTEX_IMAGE_SIZE")
        or get_image_model("vertex_image_size", DEFAULT_VERTEX_IMAGE_SIZE)
    ).strip().upper()
    return value if value in VALID_IMAGE_SIZES else DEFAULT_VERTEX_IMAGE_SIZE


def effective_location(override: str = "") -> str:
    value = str(
        override
        or os.getenv("VERTEX_LOCATION")
        or get_image_model("vertex_location", DEFAULT_VERTEX_LOCATION)
    ).strip()
    return value or DEFAULT_VERTEX_LOCATION


def get_access_token(*, force_refresh: bool = False) -> str:
    """Refresh and cache a Google OAuth2 access token from local ADC credentials."""
    adc_file = str(_adc_path())
    now = time.monotonic()
    if (
        not force_refresh
        and _TOKEN_CACHE.get("adc_path") == adc_file
        and _TOKEN_CACHE.get("token")
        and float(_TOKEN_CACHE.get("expires_at") or 0.0) > now + 120
    ):
        return str(_TOKEN_CACHE["token"])

    adc = _load_adc_json()
    cred_type = str(adc.get("type") or "").strip()
    if cred_type != "authorized_user":
        raise VertexImageError(
            f"当前仅支持 authorized_user 类型 ADC 凭证（实际: {cred_type or 'unknown'}）。"
        )
    client_id = str(adc.get("client_id") or "").strip()
    client_secret = str(adc.get("client_secret") or "").strip()
    refresh_token = str(adc.get("refresh_token") or "").strip()
    if not (client_id and client_secret and refresh_token):
        raise VertexImageError("ADC 凭证缺少 client_id / client_secret / refresh_token。")

    try:
        resp = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=20,
        )
    except requests.RequestException as exc:
        raise VertexImageError(f"刷新 Google ADC 访问令牌失败：{exc}") from exc

    if resp.status_code != 200:
        raise VertexImageError(
            f"刷新 Google ADC 令牌返回 HTTP {resp.status_code}: {resp.text[:400]}"
        )
    body = resp.json()
    access_token = str(body.get("access_token") or "").strip()
    expires_in = int(body.get("expires_in") or 3600)
    if not access_token:
        raise VertexImageError("Google OAuth2 响应未包含 access_token。")

    _TOKEN_CACHE["token"] = access_token
    _TOKEN_CACHE["expires_at"] = now + max(300, expires_in)
    _TOKEN_CACHE["adc_path"] = adc_file
    return access_token


def resolve_aspect_ratio(size: str = "") -> str:
    raw = str(size or "").strip().lower()
    if raw in {"1:1", "3:4", "4:3", "9:16", "16:9", "2:3", "3:2"}:
        return raw
    match = re.fullmatch(r"(\d+)x(\d+)", raw)
    if not match:
        return "3:4"
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        return "3:4"
    ratio = width / height
    candidates = [
        ("1:1", 1.0),
        ("3:4", 3 / 4),
        ("4:3", 4 / 3),
        ("2:3", 2 / 3),
        ("3:2", 3 / 2),
        ("9:16", 9 / 16),
        ("16:9", 16 / 9),
    ]
    best_label, _ = min(candidates, key=lambda item: abs(item[1] - ratio))
    return best_label


def _ordered_reference_paths(ref_image: Optional[str] = None, ref_images: Optional[list] = None) -> list[Path]:
    paths: list[Path] = []
    for raw in ([ref_image] if ref_image else []) + list(ref_images or []):
        text = str(raw or "").strip()
        if not text:
            continue
        p = Path(text).expanduser().resolve()
        if p.is_file() and p not in paths:
            paths.append(p)
    return paths


def _encode_reference_jpeg(path: Path, max_edge: int = 1536) -> str:
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
        if max(image.size) > max_edge:
            image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=92)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _endpoint_url(project_id: str, location: str, model: str) -> str:
    host = "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"
    return (
        f"https://{host}/v1/projects/{project_id}/locations/{location}"
        f"/publishers/google/models/{model}:generateContent"
    )


def health(project_id: str = "", model: str = "", location: str = "") -> dict:
    """Lightweight connectivity check against Vertex AI using local ADC."""
    proj = effective_project_id(project_id)
    mod = effective_model(model)
    loc = effective_location(location)
    token = get_access_token()
    url = _endpoint_url(proj, loc, mod)
    resp = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "x-goog-user-project": proj,
            "Content-Type": "application/json",
        },
        json={"contents": [{"role": "user", "parts": [{"text": "ping"}]}]},
        timeout=20,
    )
    if resp.status_code != 200:
        raise VertexImageError(f"Vertex AI HTTP {resp.status_code}: {resp.text[:300]}")
    return {
        "status": "ok",
        "engine": "vertex",
        "project_id": proj,
        "location": loc,
        "model": mod,
        "image_size": effective_image_size(),
    }


def generate_image_bytes(
    prompt: str,
    *,
    size: str = "",
    image_size: str = "",
    ref_image: Optional[str] = None,
    ref_images: Optional[list] = None,
    project_id: str = "",
    model: str = "",
    location: str = "",
    request_info: Optional[dict] = None,
    timeout: int = 120,
) -> tuple[bytes, float, str]:
    """Generate one image via Vertex AI Nano Banana 3; returns (bytes, elapsed, ext)."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise VertexImageError("Vertex 生图提示词不能为空。")

    proj = effective_project_id(project_id)
    mod = effective_model(model)
    loc = effective_location(location)
    resolved_img_size = effective_image_size(image_size)
    aspect_ratio = resolve_aspect_ratio(size)
    ref_paths = _ordered_reference_paths(ref_image, ref_images)

    parts: list[dict] = []
    for path in ref_paths:
        parts.append({"inlineData": {"mimeType": "image/jpeg", "data": _encode_reference_jpeg(path)}})
    parts.append({"text": prompt})

    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "imageConfig": {
                "aspectRatio": aspect_ratio,
                "imageSize": resolved_img_size,
            },
        },
    }

    url = _endpoint_url(proj, loc, mod)
    last_error = ""
    started = time.monotonic()

    for attempt in range(2):
        token = get_access_token(force_refresh=(attempt > 0))
        try:
            resp = requests.post(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "x-goog-user-project": proj,
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            last_error = f"Vertex AI 网络异常：{exc}"
            if attempt == 0:
                time.sleep(2)
                continue
            raise VertexImageError(last_error) from exc

        if resp.status_code == 401 and attempt == 0:
            last_error = f"Vertex AI HTTP 401: {resp.text[:300]}"
            continue
        if resp.status_code in {429, 500, 502, 503, 504} and attempt == 0:
            last_error = f"Vertex AI HTTP {resp.status_code}: {resp.text[:300]}"
            time.sleep(2)
            continue
        if resp.status_code != 200:
            raise VertexImageError(f"Vertex AI HTTP {resp.status_code}: {resp.text[:500]}")

        body = resp.json()
        for cand in body.get("candidates", []):
            for part in cand.get("content", {}).get("parts", []):
                inline = part.get("inlineData") or part.get("inline_data")
                if inline and inline.get("data"):
                    raw = base64.b64decode(inline["data"])
                    mime = str(inline.get("mimeType") or inline.get("mime_type") or "").lower()
                    ext = ".png" if "png" in mime else ".jpg"
                    with Image.open(io.BytesIO(raw)) as im:
                        out_w, out_h = im.size
                        im.verify()
                    elapsed = round(time.monotonic() - started, 3)
                    if request_info is not None:
                        request_info.update(
                            model_name=mod,
                            engine="vertex",
                            project_id=proj,
                            location=loc,
                            image_size=resolved_img_size,
                            aspect_ratio=aspect_ratio,
                            resolved_size=f"{out_w}x{out_h}",
                            width=out_w,
                            height=out_h,
                            generation_mode="img2img" if ref_paths else "text2img",
                            ref_image=str(ref_paths[0]) if ref_paths else "",
                            ref_images=[str(p) for p in ref_paths],
                            reference_count=len(ref_paths),
                        )
                    return raw, elapsed, ext

        finish_reasons = [c.get("finishReason") for c in body.get("candidates", [])]
        block_reason = (body.get("promptFeedback") or {}).get("blockReason", "")
        raise VertexImageError(
            f"Vertex AI 未返回图片（finishReason={finish_reasons}, blockReason={block_reason}）"
        )

    raise VertexImageError(last_error or "Vertex AI 生图失败。")


def generate(
    theme: str,
    prompt: str,
    size: str = "",
    source: str = "cron",
    ref_image: Optional[str] = None,
    ref_images: Optional[list] = None,
    *,
    request_info: Optional[dict] = None,
    image_size: str = "",
) -> Optional[str]:
    """Generate and persist one Nano Banana 3 image; returns saved path or None."""
    info = request_info if request_info is not None else {}
    try:
        data, elapsed, _ext = generate_image_bytes(
            prompt,
            size=size,
            image_size=image_size,
            ref_image=ref_image,
            ref_images=ref_images,
            request_info=info,
        )
    except Exception as exc:
        print(f"ERROR: Vertex AI Nano Banana 3 failed: {exc}", file=sys.stderr, flush=True)
        return None

    model_name = str(info.get("model_name") or DEFAULT_VERTEX_MODEL)
    resolved_size = str(info.get("resolved_size") or "")
    path, filename, created_at = save_image(
        data,
        theme,
        model_name,
        target_size=resolved_size,
        filename_theme=theme or "banana3",
    )
    metadata = {
        **info,
        "model_name": model_name,
        "size": resolved_size,
        "source": source,
        "engine": "vertex",
        "fallback_used": False,
        "fallback_from": "",
        "fallback_to": "",
    }
    update_metadata(filename, theme, prompt, model_name, created_at, elapsed, extra_metadata=metadata)
    print(
        f"🍌 Vertex AI {model_name} ({info.get('image_size')}, {resolved_size}) done in {elapsed}s -> {filename}",
        file=sys.stderr,
        flush=True,
    )
    return path
