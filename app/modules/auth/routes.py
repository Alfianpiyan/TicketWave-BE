"""
Auth routes: Register, Login, Logout (Revocation), Refresh Token, Profile, Email Verification, Password Reset.

URL pattern: /api/auth/* (resource-based, bukan role-based).
"""

from datetime import datetime, timezone
from flask import Blueprint, current_app, request
from flask_jwt_extended import (
    create_access_token,
    create_refresh_token,
    decode_token,
    get_jwt,
    get_jwt_identity,
    jwt_required,
)
from marshmallow import ValidationError

from app.config.extensions import db
from app.models.revoked_token import RevokedToken
from app.models.user import User
from app.modules.auth.schema import (
    LoginSchema,
    RegisterSchema,
    RequestPasswordResetSchema,
    ResetPasswordSchema,
    UpdateProfileSchema,
)
from app.utils.email_service import (
    is_smtp_configured,
    send_password_reset_email,
    send_verification_email,
)
from app.utils.responses import error_response, success_response

auth_bp = Blueprint("auth", __name__)


def _backend_base_url():
    return request.host_url.rstrip("/") if request.host_url else "http://localhost:5000"


def _revoke_token_jti(jti, token_type="access", user_id=None, exp_ts=None):
    if not jti:
        return
    if db.session.query(RevokedToken.id).filter_by(jti=jti).first() is not None:
        return
    expires_at = None
    if isinstance(exp_ts, (int, float)):
        expires_at = datetime.fromtimestamp(exp_ts, tz=timezone.utc).replace(tzinfo=None)
    db.session.add(
        RevokedToken(
            jti=jti,
            token_type=(token_type or "access")[:16],
            user_id=user_id,
            expires_at=expires_at,
        )
    )


# --- REGISTER ---
@auth_bp.post("/register")
def register():
    """
    Register user baru (role: user only).
    Admin & Officer dibuat lewat sistem, bukan self-register.
    """
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return error_response("Invalid JSON payload", status_code=400)

    try:
        schema = RegisterSchema()
        data = schema.load(payload)
    except ValidationError as err:
        return error_response("Validation failed", errors=err.messages, status_code=400)

    email_norm = data["email"].strip().lower()
    phone_norm = data["phone"].strip()

    if User.query.filter_by(email=email_norm).first():
        return error_response("Email already registered", status_code=409)

    if User.query.filter_by(phone=phone_norm).first():
        return error_response("Phone number already registered", status_code=409)

    new_user = User(
        name=data["name"].strip(),
        email=email_norm,
        phone=phone_norm,
        role="user",
        email_verified=False,
    )
    new_user.set_password(data["password"])

    verification_token = new_user.generate_email_verification_token()

    db.session.add(new_user)
    db.session.commit()

    verification_link = f"{_backend_base_url()}/api/auth/verify-email/{verification_token}"
    email_result = send_verification_email(new_user.email, new_user.name, verification_link)

    response_data = {
        "user": new_user.to_dict(),
        "email_sent": bool(email_result.get("sent")),
        "email_delivery": email_result.get("mode"),
    }
    if not email_result.get("sent"):
        # Mode dev/log-only saat SMTP belum aktif: sertakan verification_token agar verifikasi akun lokal tetap bisa diuji
        response_data["verification_token"] = verification_token

    message = (
        "Registration successful. Please check your email to verify your account."
        if email_result.get("sent")
        else "Registration successful. SMTP email belum aktif; gunakan verification_token pada mode log-only untuk verifikasi."
    )

    return success_response(response_data, message, status_code=201)


# --- LOGIN ---
@auth_bp.post("/login")
def login():
    """Login untuk semua role (admin, officer, user)."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return error_response("Invalid JSON payload", status_code=400)

    try:
        schema = LoginSchema()
        data = schema.load(payload)
    except ValidationError as err:
        return error_response("Validation failed", errors=err.messages, status_code=400)

    user = User.query.filter_by(email=data["email"].strip().lower()).first()

    if not user or not user.check_password(data["password"]):
        return error_response("Invalid email or password", status_code=401)

    access_token = create_access_token(identity=str(user.id))
    refresh_token = create_refresh_token(identity=str(user.id))

    return success_response(
        {
            "user": user.to_dict(),
            "access_token": access_token,
            "refresh_token": refresh_token,
        },
        "Login successful",
        status_code=200,
    )


# --- LOGOUT (SERVER-SIDE TOKEN REVOCATION) ---
@auth_bp.post("/logout")
@jwt_required()
def logout():
    """
    Cabut access token saat ini (dan refresh_token opsional bila valid milik user yang sama).
    """
    jwt_payload = get_jwt()
    raw_identity = get_jwt_identity()
    try:
        user_id = int(raw_identity)
    except (TypeError, ValueError):
        user_id = None

    _revoke_token_jti(
        jti=jwt_payload.get("jti"),
        token_type=jwt_payload.get("type", "access"),
        user_id=user_id,
        exp_ts=jwt_payload.get("exp"),
    )

    body = request.get_json(silent=True) or {}
    refresh_token = body.get("refresh_token") if isinstance(body, dict) else None
    if isinstance(refresh_token, str) and refresh_token.strip():
        try:
            decoded_refresh = decode_token(refresh_token.strip())
            if str(decoded_refresh.get("sub")) == str(raw_identity):
                _revoke_token_jti(
                    jti=decoded_refresh.get("jti"),
                    token_type=decoded_refresh.get("type", "refresh"),
                    user_id=user_id,
                    exp_ts=decoded_refresh.get("exp"),
                )
        except Exception:
            pass

    db.session.commit()
    return success_response(None, "Logout successful", status_code=200)


# --- REFRESH TOKEN ---
@auth_bp.post("/refresh")
@jwt_required(refresh=True)
def refresh():
    """Refresh access token pakai refresh token."""
    current_user_id = get_jwt_identity()
    try:
        user = User.query.get(int(current_user_id))
    except (TypeError, ValueError):
        user = None

    if not user:
        return error_response("User not found", status_code=404)

    new_access_token = create_access_token(identity=str(user.id))

    return success_response(
        {"access_token": new_access_token},
        "Token refreshed successfully",
        status_code=200,
    )


# --- GET CURRENT USER ---
@auth_bp.get("/me")
@jwt_required()
def get_current_user():
    """Get current logged-in user profile."""
    current_user_id = get_jwt_identity()
    try:
        user = User.query.get(int(current_user_id))
    except (TypeError, ValueError):
        user = None

    if not user:
        return error_response("User not found", status_code=404)

    return success_response(user.to_dict(), "User retrieved", status_code=200)


# --- UPDATE CURRENT USER PROFILE ---
@auth_bp.put("/me")
@jwt_required()
def update_current_user():
    """Perbarui profil akun pengguna yang sedang login (name, phone)."""
    current_user_id = get_jwt_identity()
    try:
        user = User.query.get(int(current_user_id))
    except (TypeError, ValueError):
        user = None

    if not user:
        return error_response("User not found", status_code=404)

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return error_response("Invalid JSON payload", status_code=400)

    try:
        schema = UpdateProfileSchema()
        data = schema.load(payload)
    except ValidationError as err:
        return error_response("Validation failed", errors=err.messages, status_code=400)

    if not data:
        return error_response("Tidak ada data profil yang diubah", status_code=400)

    if "name" in data and data["name"] is not None:
        user.name = data["name"].strip()

    if "phone" in data:
        new_phone = data["phone"].strip() if isinstance(data["phone"], str) and data["phone"].strip() else None
        if new_phone and new_phone != user.phone:
            existing_phone = User.query.filter(
                User.phone == new_phone,
                User.id != user.id,
            ).first()
            if existing_phone:
                return error_response("Phone number already registered", status_code=409)
        user.phone = new_phone

    db.session.commit()
    return success_response(user.to_dict(), "Profile updated successfully", status_code=200)


# --- VERIFY EMAIL ---
@auth_bp.get("/verify-email/<token>")
def verify_email(token):
    """Verifikasi email via token."""
    user = User.query.filter_by(email_verification_token=token).first()

    if not user or not user.verify_email_token(token):
        return error_response("Invalid or expired verification token", status_code=400)

    user.activate_email()
    db.session.commit()

    return success_response(None, "Email verified successfully. You can now login.", status_code=200)


# --- REQUEST PASSWORD RESET ---
@auth_bp.post("/request-password-reset")
def request_password_reset():
    """Request reset password (kirim email dengan reset token)."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return error_response("Invalid JSON payload", status_code=400)

    try:
        schema = RequestPasswordResetSchema()
        data = schema.load(payload)
    except ValidationError as err:
        return error_response("Validation failed", errors=err.messages, status_code=400)

    smtp_ready = is_smtp_configured()
    user = User.query.filter_by(email=data["email"].strip().lower()).first()

    delivery_mode = "smtp" if smtp_ready else "log_only"
    email_sent = False

    if user:
        reset_token = user.generate_password_reset_token()
        db.session.commit()
        reset_link = f"{current_app.config.get('FRONTEND_URL', 'http://localhost:3000')}/login?reset_token={reset_token}"
        email_result = send_password_reset_email(user.email, user.name, reset_link, reset_token)
        email_sent = bool(email_result.get("sent"))
        delivery_mode = email_result.get("mode") or delivery_mode
    else:
        email_sent = smtp_ready

    return success_response(
        {
            "email_sent": email_sent,
            "email_delivery": delivery_mode,
        },
        "If that email exists, a password reset link has been sent.",
        status_code=200,
    )


# --- RESET PASSWORD ---
@auth_bp.post("/reset-password")
def reset_password():
    """Reset password pakai token dari email."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return error_response("Invalid JSON payload", status_code=400)

    try:
        schema = ResetPasswordSchema()
        data = schema.load(payload)
    except ValidationError as err:
        return error_response("Validation failed", errors=err.messages, status_code=400)

    user = User.query.filter_by(password_reset_token=data["token"]).first()

    if not user or not user.verify_password_reset_token(data["token"]):
        return error_response("Invalid or expired reset token", status_code=400)

    user.reset_password(data["new_password"])
    db.session.commit()

    return success_response(
        None,
        "Password reset successful. You can now login with your new password.",
        status_code=200,
    )
