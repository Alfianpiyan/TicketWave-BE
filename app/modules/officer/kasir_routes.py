"""
Kasir Routes - Endpoint untuk manajemen tim petugas/kasir oleh Manager Agency.
Akses:
- Hanya bisa diakses oleh role officer yang is_manager=True (Manager Agency).
- Tidak bisa diakses oleh officer biasa atau user.
"""

from flask import Blueprint, request
from flask_jwt_extended import jwt_required

from app.config.extensions import db
from app.models.agency import Agency
from app.models.user import User
from app.utils.decorators import role_required
from app.utils.responses import error_response, success_response

kasir_bp = Blueprint("kasir", __name__)


@kasir_bp.get("/staff")
@jwt_required()
@role_required("officer")
def list_agency_staff(current_user):
    """Daftar seluruh akun petugas/kasir yang terikat ke agency milik officer/manager."""
    agency_id = current_user.effective_agency_id
    if not agency_id:
        return success_response(
            {"agency": None, "items": []},
            "Akun petugas belum terhubung ke agency.",
        )

    agency = Agency.query.get(agency_id)
    if not agency:
        return error_response("Agensi tidak ditemukan", status_code=404)

    serialized = agency.to_dict(include_officers=True)
    return success_response(
        {
            "agency": {
                "id": agency.id,
                "name": agency.name,
                "pic_name": agency.pic_name,
            },
            "items": serialized.get("officers", []),
        },
        "Daftar petugas agensi berhasil diambil",
    )


@kasir_bp.post("/register-kasir")
@jwt_required()
@role_required("officer")
def register_new_kasir(current_user):
    """
    Endpoint khusus Manager Agency untuk mendaftarkan akun Petugas/Kasir (Officer) baru
    di bawah agency yang sama.
    """
    if not current_user.is_manager:
        return error_response(
            "Akses ditolak. Hanya Manager Agency yang bisa mendaftarkan petugas.",
            status_code=403,
        )

    agency_id = current_user.effective_agency_id
    if not agency_id:
        return error_response(
            "Akun Manager Anda belum terhubung ke agency mana pun.",
            status_code=400,
        )

    agency = Agency.query.get(agency_id)
    if not agency:
        return error_response("Agensi tidak ditemukan.", status_code=404)

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return error_response("Payload JSON tidak valid", status_code=400)

    name = str(payload.get("name") or "").strip()
    email = str(payload.get("email") or "").strip().lower()
    password = str(payload.get("password") or "")
    raw_phone = payload.get("phone")
    phone = str(raw_phone).strip() if raw_phone is not None else ""
    phone = phone or None

    if len(name) < 2 or len(name) > 120:
        return error_response("Nama petugas harus 2–120 karakter", status_code=422)
    if not email or "@" not in email or "." not in email.split("@")[-1]:
        return error_response("Format email tidak valid", status_code=422)
    if len(password) < 6:
        return error_response("Password minimal 6 karakter", status_code=422)
    if phone is not None and (len(phone) < 8 or len(phone) > 20):
        return error_response("Nomor telepon harus 8–20 karakter", status_code=422)

    if User.query.filter_by(email=email).first():
        return error_response("Email sudah terdaftar", status_code=409)
    if phone is not None and User.query.filter_by(phone=phone).first():
        return error_response("Nomor telepon sudah terdaftar", status_code=409)

    new_user = User(
        name=name,
        email=email,
        phone=phone,
        role="officer",
        is_manager=False,
        agency_id=agency.id,
        email_verified=True,
    )
    new_user.set_password(password)

    db.session.add(new_user)
    db.session.commit()

    return success_response(
        {"user": new_user.to_dict()},
        "Akun petugas berhasil didaftarkan untuk agensi ini.",
        status_code=201,
    )
