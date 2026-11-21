"""
Routes modul Officer Scanner:
- GET  /api/scan/stats
- GET  /api/scan/history
- POST /api/scan/validate
- POST /api/scan/check-in
"""

from datetime import datetime, timezone
from flask import Blueprint, request
from flask_jwt_extended import get_jwt_identity, jwt_required
from sqlalchemy import func, or_

from app.config.extensions import db
from app.models.booking import Booking
from app.models.event import is_event_ended
from app.models.ticket import Ticket
from app.models.user import User
from app.utils.responses import error_response, success_response

scan_bp = Blueprint("scan", __name__)


def _format_utc_iso(dt):
    """Format DateTime UTC ke ISO-8601 dengan akhiran Z agar konsisten di klien."""
    if not dt:
        return None
    if dt.tzinfo is None:
        return f"{dt.isoformat()}Z"
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_officer_or_admin():
    """Validasi JWT user dan pastikan role adalah officer atau admin."""
    raw_identity = get_jwt_identity()
    try:
        user_id = int(raw_identity)
    except (TypeError, ValueError):
        return None, error_response(
            "Autentikasi petugas tidak valid.",
            status_code=401,
        )

    current_user = User.query.get(user_id)
    if not current_user:
        return None, error_response(
            "Akun petugas tidak ditemukan.",
            status_code=401,
        )

    if current_user.role not in ("officer", "admin"):
        return None, error_response(
            "Akses ditolak. Hanya petugas (officer) atau admin yang berwenang.",
            status_code=403,
        )

    return current_user, None


def _extract_clean_code():
    """Ekstrak dan sanitasi kode tiket / QR token dari payload JSON."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None, error_response(
            "Payload JSON tidak valid.",
            errors={"status": "TIDAK VALID"},
            status_code=400,
        )

    raw_code = data.get("code")
    if not isinstance(raw_code, str):
        return None, error_response(
            "Kode tiket atau QR token wajib berupa teks.",
            errors={"status": "TIDAK VALID"},
            status_code=400,
        )

    clean_code = raw_code.strip()
    if not clean_code or len(clean_code) > 200:
        return None, error_response(
            "Kode tiket atau QR token tidak valid atau terlalu panjang.",
            errors={"status": "TIDAK VALID"},
            status_code=400,
        )

    if any(ord(ch) < 32 or ord(ch) == 127 for ch in clean_code):
        return None, error_response(
            "Kode tiket atau QR token mengandung karakter tidak valid.",
            errors={"status": "TIDAK VALID"},
            status_code=400,
        )

    return clean_code, None


def _find_ticket_by_code(code):
    """Cari tiket berdasarkan qr_token resmi atau ticket_code (case-insensitive)."""
    ticket = Ticket.query.filter_by(qr_token=code).first()
    if ticket:
        return ticket
    return Ticket.query.filter(func.upper(Ticket.ticket_code) == code.upper()).first()


def _serialize_ticket_summary(ticket):
    """Bentuk ringkasan tiket aman tanpa membocorkan qr_token maupun field rekaan."""
    booking = ticket.booking
    event = booking.event if booking else None
    ticket_type = booking.ticket_type if booking else None
    checker = ticket.checker

    venue_text = None
    if event:
        if event.venue and event.city:
            venue_text = f"{event.venue}, {event.city}"
        else:
            venue_text = event.venue or event.city

    return {
        "id": ticket.id,
        "ticket_code": ticket.ticket_code,
        "booking_code": booking.booking_code if booking else None,
        "booking_status": booking.status if booking else None,
        "attendee_name": booking.buyer_name if booking else None,
        "buyer_name": booking.buyer_name if booking else None,
        "ticket_type": ticket_type.name if ticket_type else "Standard",
        "ticket_type_name": ticket_type.name if ticket_type else "Standard",
        "event_id": event.id if event else None,
        "event_name": event.name if event else None,
        "event_status": event.status if event else None,
        "event_date": event.event_date.isoformat() if event and event.event_date else None,
        "event_end_time": event.event_end_time.isoformat() if event and event.event_end_time else None,
        "venue": venue_text,
        "status": ticket.status,
        "checked_in_at": _format_utc_iso(ticket.checked_in_at),
        "checked_in_by": checker.name if checker else None,
    }


def _already_used_response(ticket, summary):
    checker = ticket.checker
    return error_response(
        "Tiket sudah digunakan sebelumnya.",
        errors={
            "status": "SUDAH DIGUNAKAN",
            "ticket": summary,
            "first_checked_in_at": _format_utc_iso(ticket.checked_in_at),
            "first_checked_in_by": checker.name if checker else None,
        },
        status_code=409,
    )


@scan_bp.get("/stats")
@jwt_required()
def get_scan_stats():
    """Ambil statistik ringkas check-in untuk portal Officer (Next.js & Mobile)."""
    _, auth_error = _require_officer_or_admin()
    if auth_error:
        return auth_error

    success_count = (
        db.session.query(func.count(Ticket.id))
        .filter(or_(Ticket.status == "used", Ticket.checked_in_at.isnot(None)))
        .scalar()
        or 0
    )

    paid_pool = (
        db.session.query(func.count(Ticket.id))
        .join(Booking, Ticket.booking_id == Booking.id)
        .filter(
            Booking.status == "paid",
            Ticket.status.in_(["valid", "used"]),
        )
        .scalar()
        or 0
    )

    gate_quota = max(int(paid_pool), int(success_count))

    return success_response(
        {
            "success_count": int(success_count),
            "gate_quota": int(gate_quota),
        },
        "Statistik scan berhasil dimuat.",
        200,
    )


@scan_bp.get("/history")
@jwt_required()
def get_scan_history():
    """Ambil maksimal 50 riwayat check-in terbaru dari database tanpa membocorkan qr_token."""
    _, auth_error = _require_officer_or_admin()
    if auth_error:
        return auth_error

    checked_in_tickets = (
        Ticket.query.filter(
            Ticket.status == "used",
            Ticket.checked_in_at.isnot(None),
        )
        .order_by(Ticket.checked_in_at.desc(), Ticket.id.desc())
        .limit(50)
        .all()
    )

    items = []
    for t in checked_in_tickets:
        summary = _serialize_ticket_summary(t)
        checked_at_iso = summary["checked_in_at"]
        items.append(
            {
                "id": f"checkin-{t.id}",
                "ticket_code": summary["ticket_code"],
                "booking_code": summary["booking_code"],
                "attendee_name": summary["attendee_name"],
                "buyer_name": summary["buyer_name"],
                "event_name": summary["event_name"],
                "ticket_type": summary["ticket_type"],
                "ticket_type_name": summary["ticket_type_name"],
                "timestamp": checked_at_iso,
                "scanned_at": checked_at_iso,
                "checked_in_at": checked_at_iso,
                "officer_name": summary["checked_in_by"],
                "status": "VALID",
                "result": "success",
            }
        )

    return success_response(items, "Riwayat check-in berhasil dimuat.", 200)


@scan_bp.post("/validate")
@jwt_required()
def validate_ticket():
    """
    Validasi QR token atau kode tiket secara READ-ONLY (tidak mengubah status check-in).
    """
    _, auth_error = _require_officer_or_admin()
    if auth_error:
        return auth_error

    clean_code, code_error = _extract_clean_code()
    if code_error:
        return code_error

    ticket = _find_ticket_by_code(clean_code)
    if not ticket:
        return error_response(
            "Tiket atau QR tidak ditemukan di sistem.",
            errors={"status": "TIDAK VALID"},
            status_code=404,
        )

    booking = ticket.booking
    summary = _serialize_ticket_summary(ticket)

    if (booking and booking.status == "cancelled") or ticket.status == "cancelled":
        return success_response(
            {
                "status": "DIBATALKAN",
                "code": ticket.ticket_code,
                "message": "Tiket telah dibatalkan dan tidak berlaku untuk masuk.",
                "ticket": summary,
            },
            "Tiket telah dibatalkan.",
            200,
        )

    if booking and booking.status == "expired":
        return error_response(
            "Pesanan tiket telah kedaluwarsa dan tidak berlaku.",
            errors={"status": "TIDAK VALID", "ticket": summary},
            status_code=400,
        )

    if not booking or booking.status != "paid" or ticket.status == "pending":
        return error_response(
            "Tiket belum dibayar. Selesaikan pembayaran terlebih dahulu.",
            errors={"status": "TIDAK VALID", "reason": "UNPAID", "ticket": summary},
            status_code=400,
        )

    event = booking.event
    ended, ended_reason = is_event_ended(event)
    if ended:
        return error_response(
            f"Acara telah selesai. Tiket tidak berlaku untuk masuk. ({ended_reason})",
            errors={"status": "TIDAK VALID", "reason": "EVENT_ENDED", "ticket": summary},
            status_code=400,
        )

    if ticket.status == "used" or ticket.checked_in_at is not None:
        return _already_used_response(ticket, summary)

    if ticket.status == "valid":
        return success_response(
            {
                "status": "VALID",
                "code": ticket.ticket_code,
                "message": "Tiket valid dan siap untuk konfirmasi check-in.",
                "ticket": summary,
            },
            "Tiket valid.",
            200,
        )

    return error_response(
        "Status tiket tidak dapat divalidasi untuk masuk.",
        errors={"status": "TIDAK VALID", "ticket": summary},
        status_code=400,
    )


@scan_bp.post("/check-in")
@jwt_required()
def check_in_ticket():
    """
    Eksekusi check-in tiket secara atomik sehingga tidak dapat diproses dua kali.
    """
    current_user, auth_error = _require_officer_or_admin()
    if auth_error:
        return auth_error

    clean_code, code_error = _extract_clean_code()
    if code_error:
        return code_error

    ticket = _find_ticket_by_code(clean_code)
    if not ticket:
        return error_response(
            "Tiket atau QR tidak ditemukan di sistem.",
            errors={"status": "TIDAK VALID"},
            status_code=404,
        )

    booking = ticket.booking
    summary = _serialize_ticket_summary(ticket)

    if (booking and booking.status == "cancelled") or ticket.status == "cancelled":
        return error_response(
            "Tiket telah dibatalkan dan tidak dapat di-check-in.",
            errors={"status": "TIDAK VALID", "ticket": summary},
            status_code=400,
        )

    if booking and booking.status == "expired":
        return error_response(
            "Pesanan tiket telah kedaluwarsa dan tidak dapat di-check-in.",
            errors={"status": "TIDAK VALID", "ticket": summary},
            status_code=400,
        )

    if not booking or booking.status != "paid" or ticket.status == "pending":
        return error_response(
            "Tiket belum dibayar dan tidak dapat di-check-in.",
            errors={"status": "TIDAK VALID", "reason": "UNPAID", "ticket": summary},
            status_code=400,
        )

    event = booking.event
    ended, ended_reason = is_event_ended(event)
    if ended:
        return error_response(
            f"Acara telah selesai. Tiket tidak dapat di-check-in. ({ended_reason})",
            errors={"status": "TIDAK VALID", "reason": "EVENT_ENDED", "ticket": summary},
            status_code=400,
        )

    if ticket.status == "used" or ticket.checked_in_at is not None:
        return _already_used_response(ticket, summary)

    if ticket.status != "valid":
        return error_response(
            "Status tiket tidak valid untuk check-in.",
            errors={"status": "TIDAK VALID", "ticket": summary},
            status_code=400,
        )

    checked_in_time = datetime.utcnow()
    updated_rows = (
        db.session.query(Ticket)
        .filter(
            Ticket.id == ticket.id,
            Ticket.status == "valid",
            Ticket.checked_in_at.is_(None),
        )
        .update(
            {
                Ticket.status: "used",
                Ticket.checked_in_at: checked_in_time,
                Ticket.checked_in_by: current_user.id,
            },
            synchronize_session="fetch",
        )
    )
    db.session.commit()

    db.session.refresh(ticket)
    refreshed_summary = _serialize_ticket_summary(ticket)

    if updated_rows != 1:
        return _already_used_response(ticket, refreshed_summary)

    return success_response(
        {
            **refreshed_summary,
            "status": "CHECK-IN SELESAI",
            "ticket_status": "used",
            "checked_in_at": _format_utc_iso(ticket.checked_in_at),
            "checked_in_by": current_user.name,
        },
        "Check-in berhasil dikonfirmasi.",
        200,
    )
