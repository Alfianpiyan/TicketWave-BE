"""
Checkout Routes - Endpoint untuk booking & payment tiket.

URL: /api/checkout
"""

import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import html
import ipaddress
import json
import re
import secrets
import socket
import urllib.error
import urllib.parse
import urllib.request

from flask import Blueprint, Response, current_app, has_request_context, request
from flask_jwt_extended import get_jwt_identity, jwt_required, verify_jwt_in_request
import os

from app.config.extensions import db
from app.models.booking import Booking
from app.models.event import Event, WIB_TZ, is_event_ended
from app.models.ticket import Ticket
from app.models.ticket_phase import TicketPhase
from app.models.ticket_type import TicketType
from app.models.transaction import Transaction
from app.models.user import User
from app.modules.ticket.schema import BookingDetailSchema, CheckoutSchema
from app.utils.pricing import calculate_final_price, get_active_phase
from app.utils.responses import error_response, success_response

checkout_bp = Blueprint("checkout", __name__)

MIDTRANS_SANDBOX_SNAP_URL = "https://app.sandbox.midtrans.com/snap/v1/transactions"
MIDTRANS_SANDBOX_STATUS_URL_TEMPLATE = "https://api.sandbox.midtrans.com/v2/{order_id}/status"

ALLOWED_MIDTRANS_TRANSACTION_STATUSES = {
    "settlement",
    "capture",
    "pending",
    "deny",
    "cancel",
    "expire",
    "refund",
    "partial_refund",
}
ALLOWED_MIDTRANS_FRAUD_STATUSES = {"accept", "challenge", "deny"}

# Mapping resmi Midtrans Snap enabled_payments berdasarkan preferensi UI
ENABLED_PAYMENTS_BY_PREFERENCE = {
    "virtual_account": [
        "permata_va",
        "bca_va",
        "bni_va",
        "bri_va",
        "echannel",
        "cimb_va",
        "bank_transfer",
    ],
    "transfer_bank": [
        "bank_transfer",
        "bca_va",
        "bni_va",
        "bri_va",
        "permata_va",
        "echannel",
        "cimb_va",
    ],
    "qris": [
        "other_qris",
        "gopay",
        "shopeepay",
    ],
}


class MidtransGatewayError(Exception):
    """Exception internal untuk kegagalan komunikasi Midtrans tanpa membocorkan kredensial."""

    def __init__(self, safe_message, status_code=502):
        super().__init__(safe_message)
        self.safe_message = safe_message
        self.status_code = status_code


def _is_production_environment():
    """
    Cek apakah aplikasi berjalan di mode Production (berdasarkan config TESTING atau runtime env).
    """
    is_testing = bool(current_app.config.get("TESTING", False))
    if is_testing:
        raw_prod = current_app.config.get("MIDTRANS_IS_PRODUCTION", False)
        app_env = str(current_app.config.get("APP_ENV") or "testing").strip().lower()
    else:
        raw_prod = current_app.config.get("MIDTRANS_IS_PRODUCTION")
        if raw_prod is None:
            raw_prod = os.getenv("MIDTRANS_IS_PRODUCTION", "False")
        app_env = str(
            os.getenv("FLASK_ENV") or current_app.config.get("ENV") or "development"
        ).strip().lower()

    is_prod_flag = (
        raw_prod
        if isinstance(raw_prod, bool)
        else str(raw_prod).strip().lower() == "true"
    )
    return is_prod_flag or app_env == "production"


def _get_midtrans_sandbox_server_key():
    """
    Ambil MIDTRANS_SERVER_KEY dari konfigurasi aplikasi dan pastikan mode Sandbox.
    Saat TESTING=True, baca ketat dari current_app.config tanpa fallback os.getenv
    agar unit test kredensial invalid terisolasi.
    Jangan pernah me-return atau mencetak nilai key ke client/log.
    """
    if _is_production_environment():
        raise MidtransGatewayError(
            "Konfigurasi Midtrans Production tidak diizinkan pada lingkungan Sandbox.",
            status_code=503,
        )

    is_testing = bool(current_app.config.get("TESTING", False))
    if is_testing:
        server_key = (current_app.config.get("MIDTRANS_SERVER_KEY") or "").strip()
    else:
        server_key = (
            current_app.config.get("MIDTRANS_SERVER_KEY")
            or os.getenv("MIDTRANS_SERVER_KEY")
            or ""
        ).strip()

    if not server_key or not server_key.startswith("SB-Mid-server-"):
        raise MidtransGatewayError(
            "Kredensial Midtrans Sandbox belum terkonfigurasi.",
            status_code=503,
        )
    return server_key


def _build_midtrans_basic_auth_header(server_key):
    token = base64.b64encode(f"{server_key}:".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _get_frontend_base_url():
    """
    Ambil base URL Frontend dari config/env untuk membentuk URL callback Snap Midtrans.
    Menjamin skema http/https valid dan fallback aman ke http://localhost:3000.
    """
    raw_url = (
        current_app.config.get("FRONTEND_URL")
        or os.getenv("FRONTEND_URL")
        or "http://localhost:3000"
    )
    cleaned = str(raw_url).strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
    return "http://localhost:3000"


def _is_private_or_local_host(hostname):
    host = (hostname or "").strip().lower()
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1", "10.0.2.2"):
        return True
    try:
        ip_obj = ipaddress.ip_address(host)
        return ip_obj.is_private or ip_obj.is_loopback
    except ValueError:
        return False


def _is_allowed_callback_http_url(raw_url):
    if not isinstance(raw_url, str):
        return False
    cleaned = raw_url.strip()
    if not cleaned or len(cleaned) > 512 or any(ch.isspace() for ch in cleaned):
        return False
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    frontend_host = (urllib.parse.urlparse(_get_frontend_base_url()).hostname or "").strip().lower()
    if frontend_host and host == frontend_host:
        return True
    if _is_private_or_local_host(host):
        return True
    return False


def _is_allowed_mobile_deep_link(raw_url):
    if not isinstance(raw_url, str):
        return False
    cleaned = raw_url.strip()
    if not cleaned or len(cleaned) > 512 or any(ch.isspace() for ch in cleaned):
        return False
    parsed = urllib.parse.urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme == "ticketwavemobile":
        return bool(parsed.netloc or parsed.path)
    if scheme in ("exp", "exps"):
        host = (parsed.hostname or "").strip().lower()
        if _is_private_or_local_host(host):
            return True
        if host.endswith(".exp.direct") or host.endswith(".expo.direct"):
            return True
    return False


def _append_query_param(raw_url, key, value):
    parsed = urllib.parse.urlparse(raw_url)
    existing = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    filtered = [(k, v) for (k, v) in existing if k != key]
    filtered.append((key, value))
    new_query = urllib.parse.urlencode(filtered)
    return urllib.parse.urlunparse(parsed._replace(query=new_query))


def _resolve_snap_callback_url(booking_code, raw_return_url=None):
    """
    Bentuk URL callback Midtrans Snap yang aman dan terjangkau oleh perangkat klien:
    - Tanpa return_url (Next.js default): <FRONTEND_URL>/payment/finish?booking_code=...
    - return_url http/https lokal/whitelisted (mis. Expo Web :8081): langsung ke URL tersebut + booking_code
    - return_url deep link Mobile (ticketwavemobile:// atau exp://): arahkan lewat bridge
      <origin-backend-terjangkau>/api/checkout/payment/return agar Midtrans (wajib http/https)
      tetap dapat dijangkau emulator/HP fisik lalu kembali ke pesanan yang sama di aplikasi.
    """
    default_url = (
        f"{_get_frontend_base_url()}/payment/finish"
        f"?booking_code={urllib.parse.quote(booking_code, safe='')}"
    )
    if not isinstance(raw_return_url, str) or not raw_return_url.strip():
        return default_url

    cleaned = raw_return_url.strip()
    if _is_allowed_callback_http_url(cleaned):
        return _append_query_param(cleaned, "booking_code", booking_code)

    if _is_allowed_mobile_deep_link(cleaned):
        deep_link_with_code = _append_query_param(cleaned, "booking_code", booking_code)
        backend_origin = ""
        if has_request_context() and request.host_url:
            backend_origin = request.host_url.strip().rstrip("/")
        if not backend_origin:
            backend_origin = _get_frontend_base_url()
        query = urllib.parse.urlencode(
            {
                "booking_code": booking_code,
                "app_url": deep_link_with_code,
            }
        )
        return f"{backend_origin}/api/checkout/payment/return?{query}"

    return default_url


def create_midtrans_snap_transaction(
    booking, event, ticket_type, preferred_method=None, return_url=None
):
    """
    Buat transaksi Midtrans Snap Sandbox nyata via:
    POST https://app.sandbox.midtrans.com/snap/v1/transactions
    """
    server_key = _get_midtrans_sandbox_server_key()

    callback_url = _resolve_snap_callback_url(booking.booking_code, raw_return_url=return_url)

    item_name = f"{event.name} - {ticket_type.name}"[:50]
    payload = {
        "transaction_details": {
            "order_id": booking.booking_code,
            "gross_amount": int(booking.total_price),
        },
        "customer_details": {
            "first_name": booking.buyer_name[:50],
            "email": booking.buyer_email,
            "phone": booking.buyer_phone,
        },
        "item_details": [
            {
                "id": str(ticket_type.id),
                "price": int(booking.unit_price),
                "quantity": int(booking.quantity),
                "name": item_name,
            }
        ],
        "callbacks": {
            "finish": callback_url,
            "error": callback_url,
            "pending": callback_url,
        },
        "expiry": {
            "unit": "minutes",
            "duration": 15,
        },
    }

    enabled_payments = ENABLED_PAYMENTS_BY_PREFERENCE.get(preferred_method)
    if enabled_payments:
        payload["enabled_payments"] = enabled_payments

    req = urllib.request.Request(
        MIDTRANS_SANDBOX_SNAP_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": _build_midtrans_basic_auth_header(server_key),
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw_body = resp.read().decode("utf-8")
            result = json.loads(raw_body) if raw_body else {}
    except urllib.error.HTTPError as exc:
        raise MidtransGatewayError(
            f"Gagal membuat sesi pembayaran Midtrans Sandbox (HTTP {exc.code}).",
            status_code=502,
        ) from exc
    except Exception as exc:
        raise MidtransGatewayError(
            "Gagal terhubung ke layanan Midtrans Sandbox.",
            status_code=502,
        ) from exc

    snap_token = result.get("token")
    redirect_url = result.get("redirect_url")

    if (
        not snap_token
        or not redirect_url
        or not isinstance(redirect_url, str)
        or not redirect_url.startswith("https://app.sandbox.midtrans.com/")
    ):
        raise MidtransGatewayError(
            "Respons sesi pembayaran Midtrans Sandbox tidak valid.",
            status_code=502,
        )

    return {
        "token": snap_token,
        "redirect_url": redirect_url,
    }


def fetch_midtrans_transaction_status(order_id):
    """
    Ambil status transaksi resmi dari Midtrans Get Status API Sandbox:
    GET https://api.sandbox.midtrans.com/v2/<order_id>/status
    """
    server_key = _get_midtrans_sandbox_server_key()
    url = MIDTRANS_SANDBOX_STATUS_URL_TEMPLATE.format(order_id=order_id)

    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "Authorization": _build_midtrans_basic_auth_header(server_key),
        },
        method="GET",
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw_body = resp.read().decode("utf-8")
            return json.loads(raw_body) if raw_body else {}
    except (TimeoutError, socket.timeout) as exc:
        raise MidtransGatewayError(
            "Waktu tunggu pemeriksaan status ke Midtrans habis.",
            status_code=504,
        ) from exc
    except urllib.error.HTTPError as exc:
        raise MidtransGatewayError(
            f"Gagal memeriksa status transaksi Midtrans Sandbox (HTTP {exc.code}).",
            status_code=502,
        ) from exc
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout)):
            raise MidtransGatewayError(
                "Waktu tunggu pemeriksaan status ke Midtrans habis.",
                status_code=504,
            ) from exc
        raise MidtransGatewayError(
            "Gagal menghubungi Get Status API Midtrans Sandbox.",
            status_code=502,
        ) from exc
    except Exception as exc:
        raise MidtransGatewayError(
            "Gagal menghubungi Get Status API Midtrans Sandbox.",
            status_code=502,
        ) from exc


def _gross_amount_matches(booking_total, raw_gross_amount):
    if raw_gross_amount is None:
        return False
    try:
        gross_dec = Decimal(str(raw_gross_amount).strip())
        booking_dec = Decimal(int(booking_total))
        return gross_dec == booking_dec
    except (InvalidOperation, ValueError, TypeError):
        return False


def _resolve_effective_payment_method(midtrans_data, fallback_method=None):
    payment_type = (midtrans_data.get("payment_type") or "").strip()
    va_numbers = midtrans_data.get("va_numbers")
    if isinstance(va_numbers, list) and len(va_numbers) > 0 and isinstance(va_numbers[0], dict):
        bank = (va_numbers[0].get("bank") or "").strip()
        if bank:
            return f"{payment_type}:{bank}" if payment_type else bank
    if midtrans_data.get("permata_va_number"):
        return f"{payment_type}:permata" if payment_type else "permata_va"
    if payment_type:
        return payment_type
    return fallback_method


def _upsert_transaction_record(booking, transaction_status, resolved_method, is_paid):
    effective_txn_status = (transaction_status or "pending")[:20]
    effective_txn_method = (resolved_method or "")[:30] or None
    txn = Transaction.query.filter_by(midtrans_order_id=booking.booking_code).first()
    changed = False

    if txn is None and booking.tickets:
        txn = Transaction(
            ticket_id=booking.tickets[0].id,
            midtrans_order_id=booking.booking_code,
            payment_method=effective_txn_method,
            amount=booking.total_price,
            payment_status=effective_txn_status,
            paid_at=(booking.paid_at or datetime.utcnow()) if is_paid else None,
        )
        db.session.add(txn)
        changed = True
    elif txn is not None:
        if txn.payment_status != effective_txn_status:
            txn.payment_status = effective_txn_status
            changed = True
        if effective_txn_method and txn.payment_method != effective_txn_method:
            txn.payment_method = effective_txn_method
            changed = True
        if is_paid and txn.paid_at is None:
            txn.paid_at = booking.paid_at or datetime.utcnow()
            changed = True

    return changed


def evaluate_booking_payment_state(booking, event, now_utc=None, now_wib=None):
    """
    Hitung status efektif pembayaran dan hak aksi (bayar/batal) sebuah booking
    menggunakan prioritas resmi:
    1. paid
    2. cancelled
    3. event_ended (jika belum lunas dan acara sudah berakhir, prioritas di atas expired)
    4. expired (jika belum lunas dan batas waktu pembayaran telah habis)
    5. sales_closed (jika belum lunas, acara belum berakhir, batas bayar masih berlaku, tapi event != on_sale)
    6. pending_payment (jika belum lunas, batas bayar masih berlaku, dan acara masih bisa dipesan)
    """
    if now_utc is None:
        now_utc = datetime.utcnow()

    ended, _ = is_event_ended(event, now_wib=now_wib) if event else (False, None)
    is_bookable = bool(event is not None and event.status == "on_sale" and not ended)
    is_deadline_passed = bool(
        booking.expired_at is not None and now_utc > booking.expired_at
    )

    if booking.status == "paid":
        return {
            "effective_payment_status": "paid",
            "is_payment_expired": False,
            "is_event_ended": bool(ended),
            "is_event_bookable": bool(is_bookable),
            "can_pay": False,
            "can_cancel": False,
        }

    if booking.status == "cancelled":
        return {
            "effective_payment_status": "cancelled",
            "is_payment_expired": False,
            "is_event_ended": bool(ended),
            "is_event_bookable": bool(is_bookable),
            "can_pay": False,
            "can_cancel": False,
        }

    if ended:
        return {
            "effective_payment_status": "event_ended",
            "is_payment_expired": bool(
                booking.status == "expired" or is_deadline_passed
            ),
            "is_event_ended": True,
            "is_event_bookable": False,
            "can_pay": False,
            "can_cancel": False,
        }

    if booking.status == "expired" or is_deadline_passed:
        return {
            "effective_payment_status": "expired",
            "is_payment_expired": True,
            "is_event_ended": False,
            "is_event_bookable": bool(is_bookable),
            "can_pay": False,
            "can_cancel": False,
        }

    if not is_bookable:
        return {
            "effective_payment_status": "sales_closed",
            "is_payment_expired": False,
            "is_event_ended": False,
            "is_event_bookable": False,
            "can_pay": False,
            "can_cancel": False,
        }

    is_pending = booking.status == "pending_payment"
    return {
        "effective_payment_status": "pending_payment" if is_pending else str(booking.status),
        "is_payment_expired": False,
        "is_event_ended": False,
        "is_event_bookable": True,
        "can_pay": bool(is_pending),
        "can_cancel": bool(is_pending),
    }


def _serialize_booking_for_response(booking, event, now_utc=None, now_wib=None):
    """
    Serialisasi booking beserta status efektif dan hak aksi secara read-only.
    Tetap mempertahankan booking.status mentah dari DB.
    """
    booking_dict = booking.to_dict()
    state = evaluate_booking_payment_state(
        booking, event, now_utc=now_utc, now_wib=now_wib
    )
    booking_dict["payment_url"] = booking.payment_url if state["can_pay"] else None
    booking_dict["effective_payment_status"] = state["effective_payment_status"]
    booking_dict["is_payment_expired"] = state["is_payment_expired"]
    booking_dict["is_event_ended"] = state["is_event_ended"]
    booking_dict["is_event_bookable"] = state["is_event_bookable"]
    booking_dict["can_pay"] = state["can_pay"]
    booking_dict["can_cancel"] = state["can_cancel"]
    return booking_dict


def _parse_midtrans_wib_timestamp(raw_value):
    if not isinstance(raw_value, str):
        return None
    cleaned = raw_value.strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.strptime(cleaned, "%Y-%m-%d %H:%M:%S")
        return parsed.replace(tzinfo=WIB_TZ)
    except ValueError:
        pass
    try:
        iso_str = f"{cleaned[:-1]}+00:00" if cleaned.endswith("Z") else cleaned
        parsed = datetime.fromisoformat(iso_str)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=WIB_TZ)
        return parsed.astimezone(WIB_TZ)
    except ValueError:
        return None


def _was_paid_before_ineligibility(booking, event, midtrans_data):
    """
    Verifikasi apakah transaksi Midtrans yang terlambat disinkronkan sebenarnya sudah
    dibayar sebelum batas waktu expired_at dan sebelum acara berakhir/ditutup.
    """
    raw_paid_time = midtrans_data.get("settlement_time") or midtrans_data.get(
        "transaction_time"
    )
    paid_wib = _parse_midtrans_wib_timestamp(raw_paid_time)
    if paid_wib is None:
        return False

    paid_utc = paid_wib.astimezone(timezone.utc).replace(tzinfo=None)
    if booking.expired_at is not None and paid_utc > booking.expired_at:
        return False

    if event is None or event.status != "on_sale":
        return False

    ended_at_payment, _ = is_event_ended(event, now_wib=paid_wib)
    if ended_at_payment:
        return False

    return True


def apply_midtrans_transaction_status(booking, midtrans_data):
    """
    Sinkronisasi status Booking, Ticket, dan Transaction secara idempotent dan
    tahan terhadap notifikasi tidak berurutan (out-of-order).
    """
    transaction_status = (midtrans_data.get("transaction_status") or "").strip().lower()
    if transaction_status not in ALLOWED_MIDTRANS_TRANSACTION_STATUSES:
        return False

    fraud_status = (midtrans_data.get("fraud_status") or "").strip().lower()
    resolved_method = _resolve_effective_payment_method(
        midtrans_data, fallback_method=booking.payment_method
    )

    is_paid_settlement = transaction_status == "settlement"
    is_paid_capture = transaction_status == "capture" and (
        not fraud_status or fraud_status == "accept"
    )
    is_capture_denied = transaction_status == "capture" and fraud_status == "deny"
    is_paid_event = is_paid_settlement or is_paid_capture

    changed = False

    # 1. Booking sudah PAID: lindungi dari status usang (pending/expire/cancel/deny)
    if booking.status == "paid":
        if transaction_status in ["refund", "partial_refund"]:
            booking.status = "cancelled"
            for ticket in booking.tickets:
                ticket.status = "cancelled"
            if booking.ticket_type:
                booking.ticket_type.sold_count = max(
                    0, booking.ticket_type.sold_count - booking.quantity
                )
            changed = True
            changed |= _upsert_transaction_record(
                booking, transaction_status, resolved_method, is_paid=False
            )
            return bool(changed)

        if is_paid_event:
            if resolved_method and booking.payment_method != resolved_method:
                booking.payment_method = resolved_method
                changed = True
            txn = Transaction.query.filter_by(midtrans_order_id=booking.booking_code).first()
            if txn is None:
                changed |= _upsert_transaction_record(
                    booking, transaction_status, resolved_method, is_paid=True
                )
            else:
                if txn.payment_status not in ["settlement", "capture"]:
                    txn.payment_status = transaction_status[:20]
                    changed = True
                if resolved_method:
                    target_m = resolved_method[:30]
                    if txn.payment_method != target_m:
                        txn.payment_method = target_m
                        changed = True
                if txn.paid_at is None:
                    txn.paid_at = booking.paid_at or datetime.utcnow()
                    changed = True
            return bool(changed)

        # Status pending/expire/cancel/deny yang datang terlambat setelah paid -> abaikan
        return False

    # 2. Booking sudah CANCELLED / EXPIRED: jangan kembalikan ke pending dan jangan kurangi sold_count dua kali
    if booking.status in ["cancelled", "expired"]:
        if transaction_status == "pending" or (
            transaction_status == "capture" and fraud_status == "challenge"
        ):
            return False

        if transaction_status in ["expire", "cancel", "deny", "refund", "partial_refund"] or is_capture_denied:
            effective_txn = "deny" if is_capture_denied else transaction_status
            txn = Transaction.query.filter_by(midtrans_order_id=booking.booking_code).first()
            if txn is None:
                changed |= _upsert_transaction_record(
                    booking, effective_txn, resolved_method, is_paid=False
                )
            elif txn.payment_status == "pending" or (
                transaction_status in ["refund", "partial_refund"]
                and txn.payment_status in ["settlement", "capture"]
            ):
                txn.payment_status = effective_txn[:20]
                changed = True
            return bool(changed)

        return False

    # 3. Booking masih PENDING_PAYMENT: cek kelayakan sebelum transisi ke PAID/PENDING
    event = booking.event or Event.query.get(booking.event_id)
    state = evaluate_booking_payment_state(booking, event)

    if is_paid_event:
        if state["effective_payment_status"] == "pending_payment" or _was_paid_before_ineligibility(
            booking, event, midtrans_data
        ):
            booking.mark_as_paid(payment_method=resolved_method)
            for ticket in booking.tickets:
                if ticket.status in ("pending", "cancelled"):
                    ticket.status = "valid"
            changed = True
            changed |= _upsert_transaction_record(
                booking, transaction_status, resolved_method, is_paid=True
            )
        else:
            if booking.is_expired():
                booking.expire()
                changed = True
                changed |= _upsert_transaction_record(
                    booking, "expire", resolved_method, is_paid=False
                )
            return bool(changed)
    elif transaction_status == "pending" or (
        transaction_status == "capture" and fraud_status == "challenge"
    ):
        if booking.is_expired() and state["effective_payment_status"] in ("expired", "event_ended"):
            booking.expire()
            changed = True
            changed |= _upsert_transaction_record(
                booking, "expire", resolved_method, is_paid=False
            )
            return bool(changed)
        if resolved_method and booking.payment_method != resolved_method:
            booking.payment_method = resolved_method
            changed = True
        changed |= _upsert_transaction_record(
            booking, "pending", resolved_method, is_paid=False
        )
    elif transaction_status == "expire":
        booking.expire()
        changed = True
        changed |= _upsert_transaction_record(
            booking, "expire", resolved_method, is_paid=False
        )
    elif transaction_status in ["cancel", "deny", "refund", "partial_refund"] or is_capture_denied:
        if booking.is_expired():
            booking.expire()
        else:
            booking.cancel()
        changed = True
        effective_txn = "deny" if is_capture_denied else transaction_status
        changed |= _upsert_transaction_record(
            booking, effective_txn, resolved_method, is_paid=False
        )

    return bool(changed)


def _get_guest_signing_secret():
    return str(
        current_app.config.get("SECRET_KEY")
        or current_app.config.get("JWT_SECRET_KEY")
        or "ticketwave-guest-secret"
    ).encode("utf-8")


def _generate_guest_access_token(booking):
    """Token akses HMAC terikat pada id, booking_code, dan buyer_email pesanan guest."""
    buyer_email = (booking.buyer_email or "").strip().lower()
    message = f"guest-booking:{booking.id}:{booking.booking_code}:{buyer_email}".encode("utf-8")
    return hmac.new(_get_guest_signing_secret(), message, hashlib.sha256).hexdigest()


def _verify_guest_access_token(booking, token):
    if not token or not isinstance(token, str):
        return False
    expected = _generate_guest_access_token(booking)
    return hmac.compare_digest(expected, token.strip())


def _extract_guest_token():
    header_token = (request.headers.get("X-Guest-Token") or "").strip()
    if header_token:
        return header_token
    if request.is_json:
        body = request.get_json(silent=True) or {}
        if isinstance(body, dict):
            return str(body.get("guest_token") or "").strip()
    return ""


def _get_optional_jwt_user():
    try:
        verify_jwt_in_request(optional=True)
        raw_identity = get_jwt_identity()
        if raw_identity is None:
            return None
        return User.query.get(int(raw_identity))
    except Exception:
        return None


def _authorize_booking_access(booking, allow_email_verification=False):
    """
    Validasi hak akses terhadap suatu booking.
    Mengembalikan (error_resp_or_None, include_guest_token_bool).
    """
    current_user = _get_optional_jwt_user()
    guest_token = _extract_guest_token()

    if booking.user_id is not None:
        if not current_user:
            return (
                error_response(
                    "Autentikasi akun diperlukan untuk mengakses pesanan ini.",
                    errors={"requires_verification": "login", "booking_code": booking.booking_code},
                    status_code=401,
                ),
                False,
            )
        if current_user.role == "officer":
            return (
                error_response(
                    "Akses ditolak. Akun officer tidak memiliki akses ke endpoint checkout.",
                    status_code=403,
                ),
                False,
            )
        if current_user.role == "admin" or int(current_user.id) == int(booking.user_id):
            return None, False
        return (
            error_response(
                "Akses ditolak. Pesanan ini milik pengguna lain.",
                status_code=403,
            ),
            False,
        )

    # Guest booking (booking.user_id is None)
    if current_user:
        if current_user.role == "admin":
            return None, False
        if current_user.role == "officer":
            return (
                error_response(
                    "Akses ditolak. Akun officer tidak diperbolehkan mengakses pesanan guest.",
                    status_code=403,
                ),
                False,
            )
        user_email = (current_user.email or "").strip().lower()
        buyer_email = (booking.buyer_email or "").strip().lower()
        if user_email and buyer_email and user_email == buyer_email:
            return None, True

    if guest_token:
        if _verify_guest_access_token(booking, guest_token):
            return None, True
        return (
            error_response(
                "Token akses pesanan guest tidak valid.",
                errors={"requires_verification": "guest_email", "booking_code": booking.booking_code},
                status_code=403,
            ),
            False,
        )

    if allow_email_verification:
        provided_email = (
            request.headers.get("X-Buyer-Email")
            or request.args.get("buyer_email")
            or ""
        ).strip().lower()
        if provided_email:
            if provided_email == (booking.buyer_email or "").strip().lower():
                return None, True
            return (
                error_response(
                    "Email pembeli tidak cocok dengan pesanan ini.",
                    errors={"requires_verification": "guest_email", "booking_code": booking.booking_code},
                    status_code=403,
                ),
                False,
            )

    if current_user:
        return (
            error_response(
                "Akses ditolak. Pesanan guest hanya dapat diakses oleh pemilik atau admin.",
                errors={"requires_verification": "guest_email", "booking_code": booking.booking_code},
                status_code=403,
            ),
            False,
        )

    return (
        error_response(
            "Verifikasi email pembeli atau token akses diperlukan untuk mengakses pesanan guest.",
            errors={"requires_verification": "guest_email", "booking_code": booking.booking_code},
            status_code=401,
        ),
        False,
    )


def _serialize_booking_ticket(ticket, booking, event):
    """
    Serialisasi tiket secara read-only dengan aturan keamanan masa berlaku:
    - Sebelum pembayaran lunas: status 'pending', qr_token disembunyikan (None), is_qr_active=False.
    - Jika event sudah selesai/archived/melewati jam selesai: is_qr_active=False, qr_token=None, is_event_ended=True.
    - Riwayat tiket & status DB tetap utuh.
    """
    ended, _ = is_event_ended(event) if event else (False, None)
    if booking.status != "paid":
        data = ticket.to_dict(include_qr=False)
        data["status"] = "cancelled" if booking.status in ("cancelled", "expired") else "pending"
        data["is_qr_active"] = False
        data["is_event_ended"] = ended
        return data

    is_qr_active = (ticket.status == "valid") and (not ended)
    data = ticket.to_dict(include_qr=is_qr_active)
    data["is_qr_active"] = is_qr_active
    data["is_event_ended"] = ended
    return data


def generate_booking_code():
    """Generate unique booking code: TKTW-YYYYMMDD-XXXXX"""
    date_str = datetime.utcnow().strftime("%Y%m%d")

    while True:
        random_str = secrets.token_hex(3).upper()  # 6 karakter hex
        code = f"TKTW-{date_str}-{random_str}"

        # Check uniqueness
        if not Booking.query.filter_by(booking_code=code).first():
            return code


# ---------- CHECKOUT ENDPOINT ----------
@checkout_bp.post("")
def create_checkout():
    """
    Buat booking baru (checkout) dan daftarkan transaksi Snap ke Midtrans Sandbox.
    Jika pembuatan transaksi Snap Midtrans gagal, seluruh perubahan database di-rollback.
    """
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return error_response("Payload JSON tidak valid", status_code=400)

    schema = CheckoutSchema()
    errors = schema.validate(payload)

    if errors:
        return error_response(errors, status_code=400)

    data = payload

    # Get data
    event = Event.query.get(data["event_id"])
    ticket_type = TicketType.query.get(data["ticket_type_id"])
    quantity = data["quantity"]
    preferred_payment_method = data.get("payment_method")

    # Validasi
    if not event:
        return error_response("Event not found", status_code=404)

    if event.status != "on_sale":
        return error_response("Event is not available for sale", status_code=400)

    ended, ended_reason = is_event_ended(event)
    if ended:
        return error_response(
            ended_reason or "Event sudah berakhir dan tidak tersedia untuk pembelian",
            status_code=400,
        )

    if not ticket_type:
        return error_response("Ticket type not found", status_code=404)

    if ticket_type.event_id != event.id:
        return error_response("Ticket type does not belong to this event", status_code=400)

    # Check stock
    available_stock = ticket_type.quota - ticket_type.sold_count

    if available_stock < quantity:
        return error_response(f"Not enough stock. Available: {available_stock}", status_code=400)

    # Get active phase & calculate price
    active_phase = get_active_phase(ticket_type.id)

    if active_phase:
        calc_result = calculate_final_price(ticket_type.id)
        if isinstance(calc_result, dict) and calc_result.get("final_price") is not None:
            unit_price = int(calc_result["final_price"])
        else:
            unit_price = int(
                Decimal(str(ticket_type.base_price))
                * (Decimal("100") - Decimal(str(active_phase.discount_percent)))
                / Decimal("100")
            )
        discount_percent = Decimal(str(active_phase.discount_percent))
        ticket_phase_id = active_phase.id
    else:
        unit_price = int(ticket_type.base_price)
        discount_percent = Decimal("0.00")
        ticket_phase_id = None

    total_price = unit_price * quantity

    authenticated_user = _get_optional_jwt_user()
    authenticated_user_id = authenticated_user.id if authenticated_user else None

    try:
        # Create booking
        booking = Booking(
            booking_code=generate_booking_code(),
            user_id=authenticated_user_id,
            event_id=event.id,
            ticket_type_id=ticket_type.id,
            ticket_phase_id=ticket_phase_id,
            quantity=quantity,
            unit_price=unit_price,
            discount_percent=discount_percent,
            total_price=total_price,
            buyer_name=data["buyer_name"],
            buyer_email=data["buyer_email"],
            buyer_phone=data["buyer_phone"],
            payment_method=preferred_payment_method,
            status="pending_payment",
            expired_at=datetime.utcnow() + timedelta(minutes=15),
        )

        db.session.add(booking)

        # Reserve stock
        ticket_type.sold_count += quantity

        # Create individual tickets (masih pending sampai pembayaran terverifikasi lunas)
        tickets = []
        for _ in range(quantity):
            ticket = Ticket(
                booking=booking,
                ticket_code=Ticket.generate_ticket_code(),
                qr_token=Ticket.generate_qr_token(),
                status="pending",
            )
            tickets.append(ticket)
            db.session.add(ticket)

        db.session.flush()

        txn = Transaction(
            ticket_id=tickets[0].id,
            midtrans_order_id=booking.booking_code,
            payment_method=(preferred_payment_method or "")[:30] or None,
            amount=booking.total_price,
            payment_status="pending",
        )
        db.session.add(txn)

        # Request real Midtrans Sandbox Snap transaction
        snap_result = create_midtrans_snap_transaction(
            booking=booking,
            event=event,
            ticket_type=ticket_type,
            preferred_method=preferred_payment_method,
            return_url=data.get("return_url"),
        )
        booking.payment_url = snap_result["redirect_url"]

        db.session.commit()
    except MidtransGatewayError as exc:
        db.session.rollback()
        return error_response(exc.safe_message, status_code=exc.status_code)
    except Exception:
        db.session.rollback()
        return error_response(
            "Terjadi kesalahan saat memproses pesanan dan sesi pembayaran.",
            status_code=500,
        )

    booking_dict = _serialize_booking_for_response(booking, event)
    guest_access_token = (
        _generate_guest_access_token(booking) if booking.user_id is None else None
    )

    response_payload = {
        "booking": booking_dict,
        "payment_url": booking_dict["payment_url"],
        "expired_at": booking.expired_at.isoformat(),
        "tickets_preview": [_serialize_booking_ticket(t, booking, event) for t in tickets[:3]],
        "total_tickets": len(tickets),
    }
    if guest_access_token:
        response_payload["guest_access_token"] = guest_access_token

    return success_response(
        response_payload,
        "Booking created successfully. Please complete payment within 15 minutes.",
        201,
    )


# ---------- USER BOOKING HISTORY (STRICTLY READ-ONLY) ----------
@checkout_bp.get("/my-bookings")
@jwt_required()
def get_my_bookings():
    """
    Daftar riwayat pesanan milik user yang sedang login (lintas perangkat).
    Strictly read-only; tidak memanggil Midtrans dan tidak mutasi DB.
    """
    try:
        user_id = int(get_jwt_identity())
    except (TypeError, ValueError):
        return error_response("Sesi pengguna tidak valid", status_code=401)

    current_user = User.query.get(user_id)
    if not current_user:
        return error_response("User tidak ditemukan", status_code=401)

    if current_user.role == "officer":
        return error_response(
            "Akun officer tidak memiliki riwayat pesanan pembeli.",
            status_code=403,
        )

    bookings = (
        Booking.query.filter_by(user_id=current_user.id)
        .order_by(Booking.created_at.desc(), Booking.id.desc())
        .all()
    )

    if not bookings:
        return success_response(
            {"bookings": [], "total": 0},
            "Riwayat pesanan berhasil diambil",
        )

    event_ids = {b.event_id for b in bookings}
    ticket_type_ids = {b.ticket_type_id for b in bookings}
    booking_ids = [b.id for b in bookings]

    events_by_id = {
        ev.id: ev for ev in Event.query.filter(Event.id.in_(event_ids)).all()
    }
    ticket_types_by_id = {
        tt.id: tt for tt in TicketType.query.filter(TicketType.id.in_(ticket_type_ids)).all()
    }
    tickets_by_booking = {}
    for tk in Ticket.query.filter(Ticket.booking_id.in_(booking_ids)).all():
        tickets_by_booking.setdefault(tk.booking_id, []).append(tk)

    items = []
    for b in bookings:
        ev = events_by_id.get(b.event_id)
        tt = ticket_types_by_id.get(b.ticket_type_id)
        b_tickets = tickets_by_booking.get(b.id, [])
        b_dict = _serialize_booking_for_response(b, ev)
        items.append(
            {
                "booking": b_dict,
                "event": ev.to_dict() if ev else None,
                "ticket_type": tt.to_dict() if tt else None,
                "tickets": [_serialize_booking_ticket(t, b, ev) for t in b_tickets],
            }
        )

    return success_response(
        {"bookings": items, "total": len(items)},
        "Riwayat pesanan berhasil diambil",
    )


# ---------- GET BOOKING DETAIL (STRICTLY READ-ONLY) ----------
@checkout_bp.get("/<booking_code>")
def get_booking_detail(booking_code):
    """
    Get booking detail by booking code secara strictly read-only.
    Tidak memanggil Midtrans dan tidak mengubah Booking/Ticket/Transaction/sold_count.
    Memerlukan kepemilikan akun, token guest (X-Guest-Token), atau verifikasi email pembeli.
    """
    booking = Booking.query.filter_by(booking_code=booking_code).first()

    if not booking:
        return error_response("Booking not found", status_code=404)

    auth_err, include_guest_token = _authorize_booking_access(
        booking, allow_email_verification=True
    )
    if auth_err is not None:
        return auth_err

    # Get related data
    event = Event.query.get(booking.event_id)
    ticket_type = TicketType.query.get(booking.ticket_type_id)
    tickets = Ticket.query.filter_by(booking_id=booking.id).all()

    booking_dict = _serialize_booking_for_response(booking, event)

    payload = {
        "booking": booking_dict,
        "event": event.to_dict() if event else None,
        "ticket_type": ticket_type.to_dict() if ticket_type else None,
        "tickets": [_serialize_booking_ticket(t, booking, event) for t in tickets],
    }
    if include_guest_token:
        payload["guest_access_token"] = _generate_guest_access_token(booking)

    return success_response(
        payload,
        "Booking detail retrieved successfully",
    )


# ---------- EXPLICIT SANDBOX/DEV PAYMENT STATUS SYNC ----------
@checkout_bp.post("/<booking_code>/sync-payment-status")
def sync_booking_payment_status(booking_code):
    """
    Endpoint eksplisit (POST) untuk menyinkronkan status pembayaran dari Midtrans
    Get Status API pada lingkungan Sandbox/development saat webhook tidak dapat
    menjangkau localhost.

    Keamanan:
    - Ditolak (403) pada lingkungan Production (webhook wajib menjadi mekanisme utama).
    - Membutuhkan JWT valid atau token akses guest (X-Guest-Token) (401 jika kosong).
    - Booking ber-user_id: hanya pemilik (user_id cocok) atau role admin.
    - Booking guest (user_id is None): admin, user ber-email cocok, atau pemegang X-Guest-Token sah.
    - Tidak pernah mempercayai payload status dari Frontend; selalu mengambil status
      langsung dari Midtrans menggunakan Server Key Backend.
    """
    if _is_production_environment():
        return error_response(
            "Sinkronisasi manual hanya tersedia pada lingkungan Sandbox/development. Gunakan webhook Midtrans untuk Production.",
            status_code=403,
        )

    current_user = _get_optional_jwt_user()
    guest_token = _extract_guest_token()

    if not current_user and not guest_token:
        return error_response(
            "Autentikasi diperlukan untuk menyinkronkan status pembayaran.",
            status_code=401,
        )

    booking = Booking.query.filter_by(booking_code=booking_code).first()
    if not booking:
        return error_response("Booking not found", status_code=404)

    auth_err, _ = _authorize_booking_access(booking, allow_email_verification=False)
    if auth_err is not None:
        return auth_err

    try:
        midtrans_status = fetch_midtrans_transaction_status(booking.booking_code)
    except MidtransGatewayError as exc:
        return error_response(exc.safe_message, status_code=exc.status_code)

    status_code_str = str(midtrans_status.get("status_code") or "").strip()
    if status_code_str == "404":
        event = Event.query.get(booking.event_id)
        synced_404 = False
        if booking.status == "pending_payment" and booking.is_expired():
            booking.expire()
            _upsert_transaction_record(
                booking, "expire", booking.payment_method, is_paid=False
            )
            db.session.commit()
            synced_404 = True
        booking_dict = _serialize_booking_for_response(booking, event)
        return success_response(
            {
                "booking": booking_dict,
                "tickets": [_serialize_booking_ticket(t, booking, event) for t in booking.tickets],
                "synced": synced_404,
                "midtrans_status": None,
            },
            "Transaksi belum terdaftar atau belum memilih kanal pembayaran di Midtrans.",
        )

    if (
        midtrans_status.get("order_id") != booking.booking_code
        or not _gross_amount_matches(booking.total_price, midtrans_status.get("gross_amount"))
    ):
        return error_response(
            "Data transaksi Midtrans tidak cocok dengan pesanan.",
            status_code=502,
        )

    changed = apply_midtrans_transaction_status(booking, midtrans_status)
    if changed:
        db.session.commit()

    event = Event.query.get(booking.event_id)
    booking_dict = _serialize_booking_for_response(booking, event)

    return success_response(
        {
            "booking": booking_dict,
            "tickets": [_serialize_booking_ticket(t, booking, event) for t in booking.tickets],
            "synced": bool(changed),
            "midtrans_status": midtrans_status.get("transaction_status"),
        },
        "Status pembayaran berhasil diperiksa dari Midtrans Sandbox.",
    )


# ---------- CANCEL BOOKING ----------
@checkout_bp.post("/<booking_code>/cancel")
def cancel_booking(booking_code):
    """
    Cancel booking (hanya bisa kalau masih layak bayar/batal).
    Stock akan dikembalikan dan seluruh tiket diubah menjadi cancelled.
    """
    booking = Booking.query.filter_by(booking_code=booking_code).first()

    if not booking:
        return error_response("Booking not found", status_code=404)

    auth_err, _ = _authorize_booking_access(booking, allow_email_verification=False)
    if auth_err is not None:
        return auth_err

    event = Event.query.get(booking.event_id)
    state = evaluate_booking_payment_state(booking, event)

    if booking.status == "paid":
        return error_response(
            "Pesanan yang sudah dibayar tidak dapat dibatalkan.",
            status_code=400,
        )
    if booking.status == "cancelled":
        return error_response(
            "Pesanan ini sudah dibatalkan.",
            status_code=400,
        )
    if state["effective_payment_status"] == "event_ended":
        return error_response(
            "Pesanan tidak dapat dibatalkan karena acara telah berakhir.",
            status_code=400,
        )
    if state["effective_payment_status"] == "expired":
        return error_response(
            "Pesanan tidak dapat dibatalkan karena batas waktu pembayaran telah habis.",
            status_code=400,
        )
    if not state["can_cancel"]:
        return error_response(
            "Pesanan ini tidak lagi dapat dibatalkan.",
            status_code=400,
        )

    try:
        booking.cancel()
        db.session.commit()

        booking_dict = _serialize_booking_for_response(booking, event)

        return success_response(
            {"booking": booking_dict},
            "Booking cancelled successfully",
        )
    except ValueError as e:
        return error_response(str(e), status_code=400)


# ---------- MOBILE / DEVICE PAYMENT RETURN BRIDGE (READ-ONLY) ----------
BOOKING_CODE_PATTERN = re.compile(r"^TKTW-\d{8}-[A-Z0-9]{4,16}$")


@checkout_bp.get("/payment/return")
def payment_return_bridge():
    """
    Halaman jembatan callback Midtrans Snap yang terjangkau langsung dari
    perangkat mobile (Android Emulator 10.0.2.2, HP fisik LAN, maupun Web).

    Bersifat murni read-only: tidak pernah memercayai query string untuk
    mengubah status booking menjadi paid. Pengembalian status resmi tetap
    melalui webhook Midtrans atau POST /api/checkout/<booking_code>/sync-payment-status.
    """
    raw_code = str(request.args.get("booking_code") or request.args.get("order_id") or "").strip().upper()
    booking_code = raw_code if BOOKING_CODE_PATTERN.match(raw_code) else ""

    raw_app_url = str(request.args.get("app_url") or "").strip()
    safe_app_url = ""
    if raw_app_url and (
        _is_allowed_mobile_deep_link(raw_app_url) or _is_allowed_callback_http_url(raw_app_url)
    ):
        safe_app_url = (
            _append_query_param(raw_app_url, "booking_code", booking_code)
            if booking_code
            else raw_app_url
        )

    escaped_code = html.escape(booking_code or "-")
    escaped_href = html.escape(safe_app_url, quote=True) if safe_app_url else ""
    auto_redirect_script = (
        f"<script>setTimeout(function(){{window.location.replace({json.dumps(safe_app_url)});}},150);</script>"
        if safe_app_url
        else ""
    )
    action_button = (
        f'<a class="btn" href="{escaped_href}">Kembali ke Pesanan di TicketWave</a>'
        if safe_app_url
        else ""
    )

    page_html = f"""<!doctype html>
<html lang="id">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Kembali ke TicketWave</title>
  <style>
    body {{
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #0B0F17;
      color: #F8FAFC;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      padding: 24px;
      box-sizing: border-box;
    }}
    .card {{
      width: 100%;
      max-width: 420px;
      background: #111827;
      border: 1px solid #1F2937;
      border-radius: 20px;
      padding: 24px;
      text-align: center;
    }}
    h1 {{ font-size: 20px; margin: 0 0 8px; }}
    p {{ font-size: 14px; color: #94A3B8; line-height: 1.5; margin: 0 0 16px; }}
    .code {{
      display: inline-block;
      padding: 6px 12px;
      border-radius: 10px;
      background: rgba(0, 128, 242, 0.14);
      color: #38BDF8;
      font-family: monospace;
      font-weight: 700;
      font-size: 14px;
      margin-bottom: 18px;
    }}
    .btn {{
      display: block;
      width: 100%;
      padding: 13px 16px;
      border-radius: 12px;
      background: #0080F2;
      color: #FFFFFF;
      text-decoration: none;
      font-weight: 700;
      font-size: 14px;
      box-sizing: border-box;
      margin-bottom: 14px;
    }}
    .hint {{ font-size: 12px; color: #64748B; margin: 0; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Kembali ke TicketWave</h1>
    <p>Sesi halaman Midtrans selesai. Status pembayaran akan diverifikasi secara resmi dari server pada detail pesanan Anda.</p>
    <div class="code">{escaped_code}</div>
    {action_button}
    <p class="hint">Jika aplikasi tidak terbuka otomatis, tutup jendela browser ini (ikon X) lalu tekan "Periksa Status Pembayaran" pada detail pesanan.</p>
  </div>
  {auto_redirect_script}
</body>
</html>"""

    return Response(page_html, status=200, mimetype="text/html; charset=utf-8")


# ---------- MIDTRANS PAYMENT NOTIFICATION (WEBHOOK) ----------
@checkout_bp.post("/payment/notification")
def payment_notification():
    """
    Webhook dari Midtrans untuk update status payment.

    Keamanan & Aturan Bisnis:
    1. Verifikasi SHA-512 signature_key = SHA512(order_id + status_code + gross_amount + ServerKey)
       menggunakan hmac.compare_digest.
    2. Validasi status_code, transaction_status, fraud_status, order_id, dan gross_amount.
    3. Idempotent dan aman terhadap notifikasi berulang atau tidak berurutan.
    4. Menangani settlement, capture (accept/challenge/deny), pending, expire, cancel, deny, refund, partial_refund.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error_response("Invalid notification payload", status_code=400)

    order_id = str(data.get("order_id") or "").strip()
    status_code = str(data.get("status_code") or "").strip()
    gross_amount = str(data.get("gross_amount") or "").strip()
    signature_key = str(data.get("signature_key") or "").strip()
    transaction_status = str(data.get("transaction_status") or "").strip().lower()
    fraud_status = str(data.get("fraud_status") or "").strip().lower()

    if not order_id or not status_code or not gross_amount or not signature_key or not transaction_status:
        return error_response("Missing required notification fields", status_code=400)

    if not (status_code.isdigit() and len(status_code) == 3):
        return error_response("Invalid status_code format", status_code=400)

    if transaction_status not in ALLOWED_MIDTRANS_TRANSACTION_STATUSES:
        return error_response("Unsupported transaction_status", status_code=400)

    if fraud_status and fraud_status not in ALLOWED_MIDTRANS_FRAUD_STATUSES:
        return error_response("Invalid fraud_status", status_code=400)

    try:
        server_key = _get_midtrans_sandbox_server_key()
    except MidtransGatewayError as exc:
        return error_response(exc.safe_message, status_code=exc.status_code)

    raw_signature_input = f"{order_id}{status_code}{gross_amount}{server_key}".encode("utf-8")
    expected_signature = hashlib.sha512(raw_signature_input).hexdigest()

    if not hmac.compare_digest(expected_signature.lower(), signature_key.lower()):
        return error_response("Invalid signature", status_code=403)

    booking = Booking.query.filter_by(booking_code=order_id).first()
    if not booking:
        return error_response("Booking not found", status_code=404)

    if not _gross_amount_matches(booking.total_price, gross_amount):
        return error_response("Gross amount mismatch", status_code=400)

    if apply_midtrans_transaction_status(booking, data):
        db.session.commit()

    return success_response(
        {
            "booking_code": booking.booking_code,
            "status": booking.status,
            "payment_method": booking.payment_method,
        },
        "Payment notification processed",
    )
