"""
Helper functions untuk pricing & discount logic.
Semua pembulatan memakai Decimal ROUND_HALF_UP ke rupiah bulat agar konsisten
antara katalog publik, detail event, ringkasan checkout, booking, dan Midtrans.
"""

from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from app.models.ticket_phase import TicketPhase
from app.models.ticket_type import TicketType


def get_active_phase(ticket_type_id, check_date=None):
    """
    Ambil phase yang aktif pada tanggal tertentu.

    Args:
        ticket_type_id: ID ticket type
        check_date: Tanggal pengecekan (default: hari ini)

    Returns:
        TicketPhase object atau None
    """
    if check_date is None:
        check_date = date.today()

    return TicketPhase.query.filter(
        TicketPhase.ticket_type_id == ticket_type_id,
        TicketPhase.start_date <= check_date,
        TicketPhase.end_date >= check_date
    ).order_by(TicketPhase.start_date.asc(), TicketPhase.id.asc()).first()


def calculate_final_price(ticket_type_id, check_date=None):
    """
    Hitung harga final berdasarkan phase yang aktif dengan presisi Decimal.

    Args:
        ticket_type_id: ID ticket type
        check_date: Tanggal pengecekan (default: hari ini)

    Returns:
        {
            "base_price": 750000,
            "active_phase": {...} atau None,
            "discount_percent": 20.0,
            "discount_amount": 150000,
            "final_price": 600000
        }
        atau None kalau ticket_type tidak ditemukan
    """
    if not isinstance(ticket_type_id, int) or isinstance(ticket_type_id, bool):
        return None

    ticket_type = TicketType.query.get(ticket_type_id)
    if not ticket_type:
        return None

    base = Decimal(str(ticket_type.base_price))
    base_display = int(base) if base == base.to_integral_value() else float(base)
    active_phase = get_active_phase(ticket_type_id, check_date)

    if active_phase and active_phase.discount_percent is not None and Decimal(str(active_phase.discount_percent)) > 0:
        pct = Decimal(str(active_phase.discount_percent))
        discount_amount = int((base * pct / Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        final_price = int((base - Decimal(discount_amount)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if final_price < 0:
            final_price = 0

        return {
            "base_price": base_display,
            "active_phase": active_phase.to_dict(),
            "discount_percent": float(pct),
            "discount_amount": discount_amount,
            "final_price": final_price,
        }

    return {
        "base_price": base_display,
        "active_phase": active_phase.to_dict() if active_phase else None,
        "discount_percent": float(active_phase.discount_percent) if active_phase and active_phase.discount_percent is not None else 0.0,
        "discount_amount": 0,
        "final_price": int(base.quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
    }


def get_next_phase(ticket_type_id, current_date=None):
    """
    Ambil phase berikutnya setelah tanggal tertentu.

    Args:
        ticket_type_id: ID ticket type
        current_date: Tanggal referensi (default: hari ini)

    Returns:
        TicketPhase object atau None
    """
    if current_date is None:
        current_date = date.today()

    return TicketPhase.query.filter(
        TicketPhase.ticket_type_id == ticket_type_id,
        TicketPhase.start_date > current_date
    ).order_by(TicketPhase.start_date.asc()).first()
