"""Logos and photos used inside signatures, served to recipients by an unguessable link."""

from __future__ import annotations

import io
import uuid

from django.conf import settings
from django.core import signing
from PIL import Image, UnidentifiedImageError

from audit.actors import Actor
from audit.services import record_event
from core import tenancy
from core.errors import NotFoundError, ValidationFailedError
from crm.templates.models import SignatureImage

SALT = "crm.signature-image"
PUBLIC_PATH = "/api/v1/crm-public/signature-images"
FORMATS = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif", "WEBP": "image/png"}


def _prepare(data: bytes) -> tuple[bytes, str, int, int]:
    """Check the upload and re-encode it, so only plain pixels are ever stored."""
    if len(data) > settings.CRM_SIGNATURE_IMAGE_MAX_BYTES:
        raise ValidationFailedError("image too large", errors={"file": "too_large"})
    try:
        image = Image.open(io.BytesIO(data))
        kind = str(image.format)
        if kind not in FORMATS or image.width * image.height > Image.MAX_IMAGE_PIXELS:  # type: ignore[operator]
            raise ValidationFailedError("invalid image", errors={"file": "invalid_image"})
        image.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValidationFailedError("invalid image", errors={"file": "invalid_image"}) from exc
    limit = settings.CRM_SIGNATURE_IMAGE_MAX_SIDE
    image.thumbnail((limit, limit))
    target = "JPEG" if kind == "JPEG" else "PNG"
    out = io.BytesIO()
    image.convert("RGB" if target == "JPEG" else "RGBA").save(out, target)
    return out.getvalue(), FORMATS[target], image.width, image.height


def upload(*, workspace_id: uuid.UUID, actor: Actor, data: bytes) -> SignatureImage:
    content, content_type, width, height = _prepare(data)
    row = SignatureImage.objects.create(
        workspace_id=workspace_id,
        content=content,
        content_type=content_type,
        width=width,
        height=height,
    )
    record_event(
        action="crm.signature.image_uploaded",
        actor=actor,
        workspace_id=workspace_id,
        target_type="crm_signature_image",
        target_id=row.pk,
    )
    return row


def url_of(image: SignatureImage) -> str:
    # No expiry: mail already sent keeps showing its logo.
    token = signing.dumps({"w": str(image.workspace_id), "i": str(image.pk)}, salt=SALT)
    return f"{settings.PUBLIC_BASE_URL.rstrip('/')}{PUBLIC_PATH}/{token}"


def read(token: str) -> tuple[bytes, str]:
    try:
        data = signing.loads(token, salt=SALT)
        workspace_id, image_id = uuid.UUID(data["w"]), uuid.UUID(data["i"])
    except (signing.BadSignature, KeyError, ValueError) as exc:
        raise NotFoundError("not found") from exc
    with tenancy.use_workspace(workspace_id):
        row = SignatureImage.objects.for_workspace(workspace_id).filter(pk=image_id).first()
        if row is None:
            raise NotFoundError("not found")
        return bytes(row.content), row.content_type
