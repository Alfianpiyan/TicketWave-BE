"""
Marshmallow schema untuk validasi input di modul auth.
"""

from marshmallow import Schema, fields, validate, validates, ValidationError


class RegisterSchema(Schema):
    """Schema untuk register user baru"""
    name = fields.String(
        required=True,
        validate=validate.Length(min=2, max=120),
        error_messages={"required": "Name is required"}
    )
    email = fields.Email(
        required=True,
        error_messages={"required": "Email is required", "invalid": "Invalid email format"}
    )
    phone = fields.String(
        required=True,
        validate=validate.Length(min=10, max=20),
        error_messages={"required": "Phone number is required"}
    )
    password = fields.String(
        required=True,
        validate=validate.Length(min=8),
        error_messages={
            "required": "Password is required",
            "invalid": "Password must be at least 8 characters"
        }
    )

    @validates("phone")
    def validate_phone(self, value, **kwargs):
        """Validasi format phone number (harus angka)"""
        if not value.replace("+", "").replace("-", "").replace(" ", "").isdigit():
            raise ValidationError("Phone number must contain only numbers")


class LoginSchema(Schema):
    """Schema untuk login"""
    email = fields.Email(
        required=True,
        error_messages={"required": "Email is required", "invalid": "Invalid email format"}
    )
    password = fields.String(
        required=True,
        error_messages={"required": "Password is required"}
    )


class UpdateProfileSchema(Schema):
    """Schema untuk pembaruan profil pengguna sendiri (PUT /api/auth/me)"""
    name = fields.String(
        required=False,
        validate=validate.Length(min=2, max=120),
    )
    phone = fields.String(
        required=False,
        allow_none=True,
        validate=validate.Length(min=10, max=20),
    )

    @validates("name")
    def validate_name(self, value, **kwargs):
        if value is not None and len(value.strip()) < 2:
            raise ValidationError("Name must be at least 2 characters")

    @validates("phone")
    def validate_phone(self, value, **kwargs):
        if value is None:
            return
        cleaned = value.strip()
        if not cleaned.replace("+", "").replace("-", "").replace(" ", "").isdigit():
            raise ValidationError("Phone number must contain only numbers")


class RefreshTokenSchema(Schema):
    """Schema untuk refresh token (optional, kalau mau validasi refresh token di body)"""
    pass


class VerifyEmailSchema(Schema):
    """Schema untuk verify email via token"""
    token = fields.String(
        required=True,
        error_messages={"required": "Verification token is required"}
    )


class RequestPasswordResetSchema(Schema):
    """Schema untuk request reset password"""
    email = fields.Email(
        required=True,
        error_messages={"required": "Email is required", "invalid": "Invalid email format"}
    )


class ResetPasswordSchema(Schema):
    """Schema untuk reset password"""
    token = fields.String(
        required=True,
        error_messages={"required": "Reset token is required"}
    )
    new_password = fields.String(
        required=True,
        validate=validate.Length(min=8),
        error_messages={
            "required": "New password is required",
            "invalid": "Password must be at least 8 characters"
        }
    )
