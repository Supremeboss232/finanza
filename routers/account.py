from io import BytesIO
import base64
import json
from pathlib import Path
import uuid

from fastapi import APIRouter, File, HTTPException, UploadFile, status
from PIL import Image, UnidentifiedImageError
from sqlalchemy import select

from deps import CurrentUserDep, SessionDep
from models import UserSettings

router = APIRouter(prefix="/api/v1/account", tags=["account"])

UPLOAD_DIR = Path("static") / "uploads" / "profile_pics"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
MAX_AVATAR_BYTES = 5 * 1024 * 1024
ALLOWED_FORMATS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}


def encode_avatar_for_db(contents: bytes, ext: str) -> tuple[str, str]:
    """Create a compact WebP/JPEG thumbnail data payload so avatars survive container restarts."""
    mime_map = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}
    mime = mime_map.get(ext, "image/png")
    try:
        with Image.open(BytesIO(contents)) as img:
            img = img.convert("RGBA" if ext in ("png", "webp") else "RGB")
            img.thumbnail((320, 320))
            buf = BytesIO()
            save_fmt = "WEBP" if ext == "webp" else ("PNG" if ext == "png" else "JPEG")
            img.save(buf, format=save_fmt, quality=82 if save_fmt != "PNG" else 90)
            out_bytes = buf.getvalue()
            out_mime = "image/webp" if save_fmt == "WEBP" else ("image/png" if save_fmt == "PNG" else "image/jpeg")
            return base64.b64encode(out_bytes).decode("ascii"), out_mime
    except Exception:
        if len(contents) <= 350 * 1024:
            return base64.b64encode(contents).decode("ascii"), mime
        return "", mime


@router.post("/upload-profile-picture")
async def upload_profile_picture(
    current_user: CurrentUserDep,
    db_session: SessionDep,
    file: UploadFile = File(...),
):
    """Validate uploaded profile image via Pillow, save safely, and persist URL in UserSettings."""
    if not file or not file.filename:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No file uploaded")

    contents = await file.read()
    if not contents or len(contents) > MAX_AVATAR_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Image must be non-empty and under 5 MB",
        )

    try:
        with Image.open(BytesIO(contents)) as img:
            img.verify()
        with Image.open(BytesIO(contents)) as img2:
            fmt = (img2.format or "").upper()
    except (UnidentifiedImageError, Exception):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid image file. Allowed formats: JPEG, PNG, WEBP, GIF",
        )

    ext = ALLOWED_FORMATS.get(fmt)
    if not ext:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported image format. Allowed: JPEG, PNG, WEBP, GIF",
        )

    filename = f"{current_user.id}_{uuid.uuid4().hex[:12]}.{ext}"
    save_path = UPLOAD_DIR / filename
    save_path.write_bytes(contents)
    public_url = f"/static/uploads/profile_pics/{filename}"
    avatar_b64, avatar_mime = encode_avatar_for_db(contents, ext)

    res = await db_session.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings_row = res.scalar_one_or_none()
    if settings_row is None:
        settings_row = UserSettings(user_id=current_user.id)
        db_session.add(settings_row)
    try:
        prefs = json.loads(settings_row.preferences) if settings_row.preferences else {}
    except Exception:
        prefs = {}
    prefs["avatar_url"] = public_url
    prefs["profile_picture_url"] = public_url
    if avatar_b64:
        prefs["profile_picture_data"] = avatar_b64
        prefs["profile_picture_mime"] = avatar_mime
    settings_row.preferences = json.dumps(prefs)
    await db_session.commit()

    return {"success": True, "url": public_url, "picture_url": public_url}
