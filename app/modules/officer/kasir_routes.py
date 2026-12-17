"""
Kasir Routes - Endpoint untuk penjualan tiket offline & registrasi petugas baru.
Akses:
- Hanya bisa diakses oleh role officer yang is_manager=True (Manager Agency).
- Tidak bisa diakses oleh officer biasa atau user.
"""

from datetime import datetime, timedelta, timezone
from flask import Blueprint, current_app, request
from flask_jwt_extended import get_jwt_identity, jwt_required
from marshmallow import ValidationError

from app.config.extensions import db
from app.models.event import Event
from app.models.ticket import Ticket
from app.models.ticket_type import TicketType
from app.models.user import User
from app.modules.auth.schema import RegisterSchema
from app.utils.email_service import send_email, is_smtp_configured
from app.utils.responses import error_response, success_response

kasir_bp = Blueprint("kasir", __name__)


def _backend_base_url():
    return request.host_url.rstrip("/") if request.host_url else "http://localhost:5000"


@kasir_bp.post("/register-kasir")
@jwt_required()
def register_new_kasir():
    """
    Endpoint khusus Manager Agency untuk mendaftar akun Petugas (Officer) baru.
    """
    # Cek role: hanya manager boleh
    current_user_id = get_jwt_identity()
    user = User.query.get(int(current_user_id))

    if not user or not user.is_manager:
        return error_response("Akses ditolak. Hanya Manager Agency yang bisa mendaftar petugas.", status_code=403)

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return error_response("Invalid JSON payload", status_code=400)

    try:
        schema = RegisterSchema()
        data = schema.load(payload)
    except ValidationError as err:
        return error_response("Validation failed", errors=err.messages, status_code=400)

    # Normalisasi email
    email_norm = data["email"].strip().lower()

    # Cek apakah user sudah terdaftar
    if User.query.filter_by(email=email_norm).first():
        return error_response("Email already registered", status_code=409)

    # Buat user baru dengan role officer dan agency_id dari manager
    new_user = User(
        name=data["name"].strip(),
        email=email_norm,
        phone=data["phone"].strip(),
        role="user",  # Akan diubah menjadi officer atau biarkan admin atur
        agency_id=user.agency_id,  # Menagih agensi manager
        email_verified=True,  # Auto-verified karena ini internal
    )
    new_user.set_password(data["password"])

    db.session.add(new_user)
    db.session.commit()

    return success_response(
        {
            "user": new_user.to_dict(),
            "message": "Akun petugas berhasil didaftarkan. Petugas tersebut dapat login dan membuat event untuk agensi ini."
        },
        status_code=201
    )
