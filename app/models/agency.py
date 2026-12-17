from datetime import datetime
from app.config.extensions import db


class Agency(db.Model):
    """
    Satu agency hanya punya 1 akun Petugas (officer_id -> users.id, role=officer).
    officer_id nullable karena saat agency baru dicatat Admin, akun Petugas
    belum tentu langsung dibuat (baru dibuat otomatis pas event pertama di-publish).
    """
    __tablename__ = "agencies"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    pic_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), nullable=False)
    phone = db.Column(db.String(20), nullable=False)
    address = db.Column(db.Text, nullable=True)
    logo_url = db.Column(db.String(500), nullable=True)  # Cloudinary URL

    officer_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, unique=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    officer = db.relationship(
        "User",
        foreign_keys=[officer_id],
        back_populates="agency",
    )
    officers = db.relationship(
        "User",
        foreign_keys="User.agency_id",
        back_populates="assigned_agency",
    )
    events = db.relationship("Event", back_populates="agency", cascade="all, delete-orphan")

    def _serialize_officer_summary(self, user):
        if not user:
            return None
        return {
            "id": user.id,
            "name": user.name,
            "email": user.email,
            "phone": user.phone,
            "role": user.role,
            "is_manager": bool(user.is_manager),
            "created_at": user.created_at.isoformat() if user.created_at else None,
        }

    def to_dict(self, include_officers=False):
        officer_map = {}
        if self.officer:
            officer_map[self.officer.id] = self.officer
        for member in self.officers or []:
            officer_map[member.id] = member

        data = {
            "id": self.id,
            "name": self.name,
            "pic_name": self.pic_name,
            "email": self.email,
            "phone": self.phone,
            "address": self.address,
            "logo_url": self.logo_url,
            "has_officer_account": len(officer_map) > 0,
            "officer_count": len(officer_map),
            "officer": self._serialize_officer_summary(self.officer),
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
        if include_officers:
            ordered = sorted(
                officer_map.values(),
                key=lambda u: (0 if u.is_manager else 1, u.id or 0),
            )
            data["officers"] = [self._serialize_officer_summary(u) for u in ordered]
        return data
