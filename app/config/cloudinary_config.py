"""
Inisialisasi Cloudinary SDK. Dipanggil sekali di app factory (create_app).
Config diambil dari environment variable (lihat .env.example).
"""

import cloudinary


def init_cloudinary(app):
    cloud_name = (app.config.get("CLOUDINARY_CLOUD_NAME") or "").strip().lstrip("@")
    api_key = (app.config.get("CLOUDINARY_API_KEY") or "").strip()
    api_secret = (app.config.get("CLOUDINARY_API_SECRET") or "").strip()
    cloudinary.config(
        cloud_name=cloud_name or None,
        api_key=api_key or None,
        api_secret=api_secret or None,
        secure=True,
    )
