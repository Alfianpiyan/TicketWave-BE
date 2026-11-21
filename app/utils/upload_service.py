"""
Helper upload gambar ke Cloudinary. Dipakai oleh module yang butuh upload
file (Event -> poster/banner, Agency -> logo, dst).

Folder Cloudinary otomatis dikelompokkan per keperluan, contoh:
    upload_image(file, folder="ticketwave/agencies/logo")
    upload_image(file, folder="ticketwave/events/poster")
"""

import re
import urllib.parse

import cloudinary
import cloudinary.uploader
from flask import current_app, has_app_context
from werkzeug.datastructures import FileStorage


class UploadError(Exception):
    """Kesalahan validasi file dari klien (422)."""


class UploadGatewayError(Exception):
    """Kesalahan konfigurasi atau komunikasi layanan penyimpanan media (503)."""


ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
MAX_FILE_SIZE_MB = 5


def _sanitized_cloudinary_credentials():
    cfg = cloudinary.config()
    if has_app_context():
        app_cfg = current_app.config
        raw_cloud = app_cfg["CLOUDINARY_CLOUD_NAME"] if "CLOUDINARY_CLOUD_NAME" in app_cfg else cfg.cloud_name
        raw_key = app_cfg["CLOUDINARY_API_KEY"] if "CLOUDINARY_API_KEY" in app_cfg else cfg.api_key
        raw_secret = app_cfg["CLOUDINARY_API_SECRET"] if "CLOUDINARY_API_SECRET" in app_cfg else cfg.api_secret
    else:
        raw_cloud = cfg.cloud_name
        raw_key = cfg.api_key
        raw_secret = cfg.api_secret
    cloud_name = str(raw_cloud or "").strip().lstrip("@")
    api_key = str(raw_key or "").strip()
    api_secret = str(raw_secret or "").strip()
    return cloud_name, api_key, api_secret


def is_cloudinary_configured() -> bool:
    cloud_name, api_key, api_secret = _sanitized_cloudinary_credentials()
    return bool(cloud_name and api_key and api_secret)


def extract_cloudinary_public_id(url_or_id: str):
    """
    Ekstrak public_id Cloudinary dari URL lengkap atau kembalikan langsung jika sudah public_id.
    Contoh:
      https://res.cloudinary.com/demo/image/upload/v1700000000/ticketwave/events/poster/abc123.png
      -> ticketwave/events/poster/abc123
    """
    if not url_or_id or not isinstance(url_or_id, str):
        return None
    raw = url_or_id.strip()
    if not raw:
        return None

    if not raw.startswith(("http://", "https://")):
        return raw

    parsed = urllib.parse.urlparse(raw)
    if "cloudinary.com" not in (parsed.netloc or "").lower():
        return None

    marker = "/upload/"
    if marker not in parsed.path:
        return None

    after_upload = parsed.path.split(marker, 1)[1].lstrip("/")
    segments = [seg for seg in after_upload.split("/") if seg]
    if not segments:
        return None

    # Lewati segmen transformasi (mengandung koma atau pola key_value sebelum versi/folder) dan versi v12345
    while segments and (
        re.match(r"^v\d+$", segments[0])
        or ("," in segments[0] and "ticketwave" not in segments[0])
        or re.match(r"^[a-z]{1,3}_[a-zA-Z0-9._-]+$", segments[0])
    ):
        segments.pop(0)

    if not segments:
        return None

    joined = "/".join(segments)
    if "." in joined.rsplit("/", 1)[-1]:
        joined = joined.rsplit(".", 1)[0]
    return joined or None


def _validate_file(file: FileStorage):
    if file is None or not file.filename:
        raise UploadError("File tidak ditemukan")

    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise UploadError(f"Format file harus salah satu dari: {', '.join(sorted(ALLOWED_EXTENSIONS))}")

    file.stream.seek(0, 2)  # pindah ke akhir file buat cek ukuran
    size_mb = file.stream.tell() / (1024 * 1024)
    file.stream.seek(0)  # balikin posisi cursor ke awal

    if size_mb > MAX_FILE_SIZE_MB:
        raise UploadError(f"Ukuran file maksimal {MAX_FILE_SIZE_MB}MB")


def upload_image(file: FileStorage, folder: str) -> dict:
    """
    Upload 1 gambar ke Cloudinary.
    Return dict berisi 'url' dan 'public_id' (public_id dipakai kalau nanti perlu hapus/replace).
    """
    _validate_file(file)

    cloud_name, api_key, api_secret = _sanitized_cloudinary_credentials()
    if not (cloud_name and api_key and api_secret):
        raise UploadGatewayError(
            "Layanan upload media (Cloudinary) belum terkonfigurasi dengan lengkap."
        )

    try:
        result = cloudinary.uploader.upload(
            file,
            folder=folder,
            resource_type="image",
            overwrite=True,
            cloud_name=cloud_name,
            api_key=api_key,
            api_secret=api_secret,
        )
    except Exception as exc:
        raise UploadGatewayError(
            "Layanan upload media (Cloudinary) tidak tersedia atau kredensial penyimpanan tidak valid."
        ) from exc

    secure_url = result.get("secure_url") if isinstance(result, dict) else None
    public_id = result.get("public_id") if isinstance(result, dict) else None
    if not secure_url:
        raise UploadGatewayError(
            "Respons layanan upload media (Cloudinary) tidak valid."
        )

    return {
        "url": secure_url,
        "public_id": public_id,
    }


def delete_image(url_or_public_id: str) -> bool:
    """Hapus gambar di Cloudinary menggunakan public_id (diekstrak otomatis bila berupa URL)."""
    public_id = extract_cloudinary_public_id(url_or_public_id)
    if not public_id:
        return False

    cloud_name, api_key, api_secret = _sanitized_cloudinary_credentials()
    if not (cloud_name and api_key and api_secret):
        return False

    try:
        cloudinary.uploader.destroy(
            public_id,
            cloud_name=cloud_name,
            api_key=api_key,
            api_secret=api_secret,
        )
        return True
    except Exception:
        return False
