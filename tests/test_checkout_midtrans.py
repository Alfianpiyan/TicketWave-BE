from datetime import date, datetime, time, timedelta, timezone
import hashlib
import io
import json
import unittest
import urllib.error
from unittest.mock import patch

from flask_jwt_extended import create_access_token

from app import create_app
from app.config.extensions import db
from app.models.agency import Agency
from app.models.booking import Booking
from app.models.event import Event, WIB_TZ
from app.models.ticket import Ticket
from app.models.ticket_phase import TicketPhase
from app.models.ticket_type import TicketType
from app.models.transaction import Transaction
from app.models.user import User


class _DummyHTTPResponse:
    def __init__(self, payload, status=201):
        self._body = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class CheckoutMidtransTestCase(unittest.TestCase):
    SANDBOX_KEY = "SB-Mid-server-TESTSANDBOXUNITKEY123456"

    def setUp(self):
        self.app = create_app("testing")
        self.app.config["TESTING"] = True
        self.app.config["MIDTRANS_SERVER_KEY"] = self.SANDBOX_KEY
        self.app.config["MIDTRANS_IS_PRODUCTION"] = False
        self.client = self.app.test_client()

        with self.app.app_context():
            db.create_all()
            agency = Agency(
                name="Test Agency",
                pic_name="Budi",
                email="agency@test.local",
                phone="081200000001",
            )
            db.session.add(agency)
            db.session.flush()

            event = Event(
                agency_id=agency.id,
                event_type="single",
                name="Test Live Concert",
                artist_name="Test Artist",
                venue="GBK Senayan",
                city="Jakarta",
                event_date=date(2026, 12, 20),
                event_time=time(19, 30),
                status="on_sale",
            )
            db.session.add(event)
            db.session.flush()

            tt = TicketType(
                event_id=event.id,
                name="Regular",
                base_price=150000,
                quota=100,
                sold_count=0,
            )
            db.session.add(tt)
            db.session.commit()

            self.event_id = event.id
            self.ticket_type_id = tt.id

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def _compute_signature(self, order_id, status_code, gross_amount, key=None):
        server_key = key if key is not None else self.SANDBOX_KEY
        raw = f"{order_id}{status_code}{gross_amount}{server_key}".encode("utf-8")
        return hashlib.sha512(raw).hexdigest()

    def _create_pending_booking_via_checkout(self, preferred_method="virtual_account"):
        captured_requests = []

        def fake_urlopen(req, timeout=15):
            captured_requests.append(
                {
                    "url": req.full_url,
                    "method": req.get_method(),
                    "headers": dict(req.header_items()),
                    "body": json.loads(req.data.decode("utf-8")) if req.data else None,
                }
            )
            if "snap/v1/transactions" in req.full_url:
                return _DummyHTTPResponse(
                    {
                        "token": "snap-unit-token-abc",
                        "redirect_url": "https://app.sandbox.midtrans.com/snap/v4/redirection/snap-unit-token-abc",
                    },
                    status=201,
                )
            return _DummyHTTPResponse({"status_code": "404"}, status=200)

        with patch("app.modules.ticket.checkout_routes.urllib.request.urlopen", side_effect=fake_urlopen):
            resp = self.client.post(
                "/api/checkout",
                json={
                    "event_id": self.event_id,
                    "ticket_type_id": self.ticket_type_id,
                    "quantity": 1,
                    "buyer_name": "E2E Unit Buyer",
                    "buyer_email": "unit@test.local",
                    "buyer_phone": "081234567890",
                    "payment_method": preferred_method,
                },
            )
        return resp, captured_requests

    def test_checkout_valid_virtual_account_creates_snap_and_transaction(self):
        resp, captured = self._create_pending_booking_via_checkout("virtual_account")
        self.assertEqual(resp.status_code, 201)
        payload = resp.get_json()
        self.assertTrue(payload["success"])

        booking_data = payload["data"]["booking"]
        self.assertEqual(booking_data["payment_method"], "virtual_account")
        self.assertEqual(booking_data["status"], "pending_payment")
        self.assertEqual(
            payload["data"]["payment_url"],
            "https://app.sandbox.midtrans.com/snap/v4/redirection/snap-unit-token-abc",
        )

        self.assertEqual(len(captured), 1)
        midtrans_req = captured[0]
        self.assertEqual(
            midtrans_req["url"],
            "https://app.sandbox.midtrans.com/snap/v1/transactions",
        )
        self.assertTrue(midtrans_req["headers"].get("Authorization", "").startswith("Basic "))
        snap_body = midtrans_req["body"]
        self.assertEqual(snap_body["transaction_details"]["order_id"], booking_data["booking_code"])
        self.assertEqual(snap_body["transaction_details"]["gross_amount"], 150000)
        self.assertIn("permata_va", snap_body["enabled_payments"])
        self.assertEqual(snap_body["expiry"]["duration"], 15)

        with self.app.app_context():
            tt = TicketType.query.get(self.ticket_type_id)
            self.assertEqual(tt.sold_count, 1)
            self.assertEqual(Booking.query.count(), 1)
            self.assertEqual(Ticket.query.count(), 1)
            txn = Transaction.query.filter_by(midtrans_order_id=booking_data["booking_code"]).first()
            self.assertIsNotNone(txn)
            self.assertEqual(txn.payment_status, "pending")
            self.assertEqual(int(txn.amount), 150000)

    def test_checkout_rejects_invalid_payment_method_enum(self):
        resp = self.client.post(
            "/api/checkout",
            json={
                "event_id": self.event_id,
                "ticket_type_id": self.ticket_type_id,
                "quantity": 1,
                "buyer_name": "Invalid Enum Buyer",
                "buyer_email": "invalid@test.local",
                "buyer_phone": "081234567890",
                "payment_method": "crypto_invalid",
            },
        )
        self.assertEqual(resp.status_code, 400)
        with self.app.app_context():
            self.assertEqual(Booking.query.count(), 0)
            self.assertEqual(Ticket.query.count(), 0)
            self.assertEqual(Transaction.query.count(), 0)
            self.assertEqual(TicketType.query.get(self.ticket_type_id).sold_count, 0)

    def test_checkout_invalid_credentials_rolls_back_without_leaking_key(self):
        # 1. Invalid / non-sandbox key format
        self.app.config["MIDTRANS_SERVER_KEY"] = "BAD-SECRET-KEY-999"
        resp = self.client.post(
            "/api/checkout",
            json={
                "event_id": self.event_id,
                "ticket_type_id": self.ticket_type_id,
                "quantity": 1,
                "buyer_name": "Bad Key Buyer",
                "buyer_email": "badkey@test.local",
                "buyer_phone": "081234567890",
                "payment_method": "virtual_account",
            },
        )
        self.assertEqual(resp.status_code, 503)
        self.assertNotIn("BAD-SECRET-KEY-999", resp.get_data(as_text=True))

        # 2. Empty key
        self.app.config["MIDTRANS_SERVER_KEY"] = ""
        resp_empty = self.client.post(
            "/api/checkout",
            json={
                "event_id": self.event_id,
                "ticket_type_id": self.ticket_type_id,
                "quantity": 1,
                "buyer_name": "Empty Key Buyer",
                "buyer_email": "emptykey@test.local",
                "buyer_phone": "081234567890",
                "payment_method": "virtual_account",
            },
        )
        self.assertEqual(resp_empty.status_code, 503)

        # 3. Production flag rejected
        self.app.config["MIDTRANS_SERVER_KEY"] = self.SANDBOX_KEY
        self.app.config["MIDTRANS_IS_PRODUCTION"] = True
        resp_prod = self.client.post(
            "/api/checkout",
            json={
                "event_id": self.event_id,
                "ticket_type_id": self.ticket_type_id,
                "quantity": 1,
                "buyer_name": "Prod Flag Buyer",
                "buyer_email": "prod@test.local",
                "buyer_phone": "081234567890",
                "payment_method": "virtual_account",
            },
        )
        self.assertEqual(resp_prod.status_code, 503)
        self.assertNotIn(self.SANDBOX_KEY, resp_prod.get_data(as_text=True))

        # 4. Sandbox key rejected upstream by Midtrans with HTTP 401 -> rollback without key leak
        self.app.config["MIDTRANS_IS_PRODUCTION"] = False
        http_401 = urllib.error.HTTPError(
            url="https://app.sandbox.midtrans.com/snap/v1/transactions",
            code=401,
            msg="Unauthorized",
            hdrs={},
            fp=io.BytesIO(b'{"error_messages":["Access denied"]}'),
        )
        with patch("app.modules.ticket.checkout_routes.urllib.request.urlopen", side_effect=http_401):
            resp_401 = self.client.post(
                "/api/checkout",
                json={
                    "event_id": self.event_id,
                    "ticket_type_id": self.ticket_type_id,
                    "quantity": 1,
                    "buyer_name": "Upstream 401 Buyer",
                    "buyer_email": "401@test.local",
                    "buyer_phone": "081234567890",
                    "payment_method": "virtual_account",
                },
            )
        self.assertEqual(resp_401.status_code, 502)
        self.assertNotIn(self.SANDBOX_KEY, resp_401.get_data(as_text=True))

        with self.app.app_context():
            self.assertEqual(Booking.query.count(), 0)
            self.assertEqual(Ticket.query.count(), 0)
            self.assertEqual(Transaction.query.count(), 0)
            self.assertEqual(TicketType.query.get(self.ticket_type_id).sold_count, 0)

    def test_webhook_rejects_invalid_signature(self):
        resp, _ = self._create_pending_booking_via_checkout()
        booking_code = resp.get_json()["data"]["booking"]["booking_code"]

        notif_resp = self.client.post(
            "/api/checkout/payment/notification",
            json={
                "order_id": booking_code,
                "status_code": "200",
                "gross_amount": "150000.00",
                "transaction_status": "settlement",
                "payment_type": "bank_transfer",
                "signature_key": "0" * 128,
            },
        )
        self.assertEqual(notif_resp.status_code, 403)
        with self.app.app_context():
            b = Booking.query.filter_by(booking_code=booking_code).first()
            self.assertEqual(b.status, "pending_payment")

    def test_webhook_rejects_gross_amount_mismatch(self):
        resp, _ = self._create_pending_booking_via_checkout()
        booking_code = resp.get_json()["data"]["booking"]["booking_code"]
        sig = self._compute_signature(booking_code, "200", "1000.00")

        notif_resp = self.client.post(
            "/api/checkout/payment/notification",
            json={
                "order_id": booking_code,
                "status_code": "200",
                "gross_amount": "1000.00",
                "transaction_status": "settlement",
                "payment_type": "bank_transfer",
                "signature_key": sig,
            },
        )
        self.assertEqual(notif_resp.status_code, 400)
        with self.app.app_context():
            b = Booking.query.filter_by(booking_code=booking_code).first()
            self.assertEqual(b.status, "pending_payment")

    def test_webhook_valid_settlement_and_idempotency(self):
        resp, _ = self._create_pending_booking_via_checkout()
        booking_code = resp.get_json()["data"]["booking"]["booking_code"]
        sig = self._compute_signature(booking_code, "200", "150000.00")

        payload = {
            "order_id": booking_code,
            "status_code": "200",
            "gross_amount": "150000.00",
            "transaction_status": "settlement",
            "fraud_status": "accept",
            "payment_type": "bank_transfer",
            "permata_va_number": "877000001234",
            "signature_key": sig,
        }

        first_resp = self.client.post("/api/checkout/payment/notification", json=payload)
        second_resp = self.client.post("/api/checkout/payment/notification", json=payload)

        self.assertEqual(first_resp.status_code, 200)
        self.assertEqual(second_resp.status_code, 200)

        with self.app.app_context():
            b = Booking.query.filter_by(booking_code=booking_code).first()
            self.assertEqual(b.status, "paid")
            self.assertEqual(b.payment_method, "bank_transfer:permata")
            self.assertEqual(Ticket.query.filter_by(booking_id=b.id).count(), 1)
            self.assertEqual(Ticket.query.filter_by(booking_id=b.id).first().status, "valid")
            self.assertEqual(TicketType.query.get(self.ticket_type_id).sold_count, 1)

            txns = Transaction.query.filter_by(midtrans_order_id=booking_code).all()
            self.assertEqual(len(txns), 1)
            self.assertEqual(txns[0].payment_status, "settlement")
            self.assertIsNotNone(txns[0].paid_at)

    def test_webhook_valid_capture_accept_marks_paid(self):
        resp, _ = self._create_pending_booking_via_checkout()
        booking_code = resp.get_json()["data"]["booking"]["booking_code"]
        sig = self._compute_signature(booking_code, "200", "150000.00")

        notif_resp = self.client.post(
            "/api/checkout/payment/notification",
            json={
                "order_id": booking_code,
                "status_code": "200",
                "gross_amount": "150000.00",
                "transaction_status": "capture",
                "fraud_status": "accept",
                "payment_type": "credit_card",
                "signature_key": sig,
            },
        )
        self.assertEqual(notif_resp.status_code, 200)
        with self.app.app_context():
            b = Booking.query.filter_by(booking_code=booking_code).first()
            self.assertEqual(b.status, "paid")
            self.assertEqual(b.payment_method, "credit_card")
            txn = Transaction.query.filter_by(midtrans_order_id=booking_code).first()
            self.assertEqual(txn.payment_status, "capture")

    def test_webhook_expire_and_cancel_invalidate_tickets_idempotently(self):
        # Expire case (posted twice)
        resp_exp, _ = self._create_pending_booking_via_checkout()
        code_exp = resp_exp.get_json()["data"]["booking"]["booking_code"]
        sig_exp = self._compute_signature(code_exp, "202", "150000.00")
        exp_payload = {
            "order_id": code_exp,
            "status_code": "202",
            "gross_amount": "150000.00",
            "transaction_status": "expire",
            "payment_type": "bank_transfer",
            "signature_key": sig_exp,
        }
        self.assertEqual(self.client.post("/api/checkout/payment/notification", json=exp_payload).status_code, 200)
        self.assertEqual(self.client.post("/api/checkout/payment/notification", json=exp_payload).status_code, 200)

        with self.app.app_context():
            b_exp = Booking.query.filter_by(booking_code=code_exp).first()
            self.assertEqual(b_exp.status, "expired")
            self.assertEqual(Ticket.query.filter_by(booking_id=b_exp.id).first().status, "cancelled")
            self.assertEqual(TicketType.query.get(self.ticket_type_id).sold_count, 0)

        # Cancel case (posted twice)
        resp_can, _ = self._create_pending_booking_via_checkout()
        code_can = resp_can.get_json()["data"]["booking"]["booking_code"]
        sig_can = self._compute_signature(code_can, "202", "150000.00")
        can_payload = {
            "order_id": code_can,
            "status_code": "202",
            "gross_amount": "150000.00",
            "transaction_status": "cancel",
            "payment_type": "bank_transfer",
            "signature_key": sig_can,
        }
        self.assertEqual(self.client.post("/api/checkout/payment/notification", json=can_payload).status_code, 200)
        self.assertEqual(self.client.post("/api/checkout/payment/notification", json=can_payload).status_code, 200)

        with self.app.app_context():
            b_can = Booking.query.filter_by(booking_code=code_can).first()
            self.assertEqual(b_can.status, "cancelled")
            self.assertEqual(Ticket.query.filter_by(booking_id=b_can.id).first().status, "cancelled")
            self.assertEqual(TicketType.query.get(self.ticket_type_id).sold_count, 0)

    def _create_user_and_token(self, email, role="user", phone=None):
        with self.app.app_context():
            u = User(
                name=f"Test {role}",
                email=email,
                phone=phone,
                role=role,
                email_verified=True,
            )
            u.set_password("UnitTestPass#2026")
            db.session.add(u)
            db.session.commit()
            token = create_access_token(identity=str(u.id))
            return u.id, token

    def test_get_booking_detail_is_strictly_read_only_and_never_calls_midtrans(self):
        resp, _ = self._create_pending_booking_via_checkout()
        resp_data = resp.get_json()["data"]
        booking_code = resp_data["booking"]["booking_code"]
        guest_token = resp_data.get("guest_access_token")
        self.assertTrue(guest_token)

        # Unauthenticated request without X-Guest-Token / X-Buyer-Email must be rejected without leaking PII
        unauth_resp = self.client.get(f"/api/checkout/{booking_code}")
        self.assertEqual(unauth_resp.status_code, 401)
        unauth_json = unauth_resp.get_json()
        self.assertNotIn("unit@test.local", str(unauth_json))
        self.assertIsNone(unauth_json.get("data"))

        with self.app.app_context():
            # Simulasikan booking pending yang sudah lewat expired_at
            b = Booking.query.filter_by(booking_code=booking_code).first()
            b.expired_at = datetime.utcnow() - timedelta(minutes=30)
            db.session.commit()

        with patch(
            "app.modules.ticket.checkout_routes.urllib.request.urlopen",
            side_effect=AssertionError("GET /api/checkout/<code> must never call Midtrans"),
        ):
            headers = {"X-Guest-Token": guest_token}
            r1 = self.client.get(f"/api/checkout/{booking_code}", headers=headers)
            r2 = self.client.get(f"/api/checkout/{booking_code}", headers=headers)

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r1.get_json()["data"]["booking"]["status"], "pending_payment")
        self.assertEqual(r2.get_json()["data"]["booking"]["status"], "pending_payment")
        # Before payment is verified, QR must stay inactive & token omitted
        t1 = r1.get_json()["data"]["tickets"][0]
        self.assertEqual(t1["status"], "pending")
        self.assertIsNone(t1["qr_token"])
        self.assertFalse(t1["is_qr_active"])

        with self.app.app_context():
            b = Booking.query.filter_by(booking_code=booking_code).first()
            self.assertEqual(b.status, "pending_payment")
            self.assertIsNone(b.paid_at)
            self.assertEqual(TicketType.query.get(self.ticket_type_id).sold_count, 1)
            txn = Transaction.query.filter_by(midtrans_order_id=booking_code).first()
            self.assertEqual(txn.payment_status, "pending")

    def test_sync_payment_status_auth_ownership_and_production_block(self):
        admin_id, admin_token = self._create_user_and_token("admin.sync@test.local", role="admin", phone="0811000001")
        owner_id, owner_token = self._create_user_and_token("unit@test.local", role="user", phone="0811000002")
        other_id, other_token = self._create_user_and_token("other@test.local", role="user", phone="0811000003")

        # 1. Booking dengan buyer_email="unit@test.local" dan user_id=None (guest)
        resp_guest, _ = self._create_pending_booking_via_checkout()
        guest_code = resp_guest.get_json()["data"]["booking"]["booking_code"]

        # 2. Booking milik owner_id dan booking guest lain dengan email asing
        with self.app.app_context():
            owned = Booking(
                booking_code="TKTW-OWNED-001",
                user_id=owner_id,
                event_id=self.event_id,
                ticket_type_id=self.ticket_type_id,
                quantity=1,
                unit_price=150000,
                discount_percent=0,
                total_price=150000,
                buyer_name="Owner User",
                buyer_email="unit@test.local",
                buyer_phone="0811000002",
                payment_method="virtual_account",
                status="pending_payment",
                expired_at=datetime.utcnow() + timedelta(minutes=15),
            )
            foreign_guest = Booking(
                booking_code="TKTW-FOREIGN-002",
                user_id=None,
                event_id=self.event_id,
                ticket_type_id=self.ticket_type_id,
                quantity=1,
                unit_price=150000,
                discount_percent=0,
                total_price=150000,
                buyer_name="Foreign Guest",
                buyer_email="stranger@test.local",
                buyer_phone="0811000099",
                payment_method="virtual_account",
                status="pending_payment",
                expired_at=datetime.utcnow() + timedelta(minutes=15),
            )
            db.session.add_all([owned, foreign_guest])
            db.session.commit()

        # Unauthenticated -> 401
        self.assertEqual(
            self.client.post(f"/api/checkout/{guest_code}/sync-payment-status").status_code,
            401,
        )

        # Owned booking: other_user -> 403, owner & admin -> 200
        with patch(
            "app.modules.ticket.checkout_routes.urllib.request.urlopen",
            return_value=_DummyHTTPResponse({"status_code": "404"}, status=200),
        ):
            self.assertEqual(
                self.client.post(
                    "/api/checkout/TKTW-OWNED-001/sync-payment-status",
                    headers={"Authorization": f"Bearer {other_token}"},
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    "/api/checkout/TKTW-OWNED-001/sync-payment-status",
                    headers={"Authorization": f"Bearer {owner_token}"},
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    "/api/checkout/TKTW-OWNED-001/sync-payment-status",
                    headers={"Authorization": f"Bearer {admin_token}"},
                ).status_code,
                200,
            )

            # Guest booking: other_user -> 403, email-matching owner -> 200, foreign_guest + owner -> 403, foreign_guest + admin -> 200
            self.assertEqual(
                self.client.post(
                    f"/api/checkout/{guest_code}/sync-payment-status",
                    headers={"Authorization": f"Bearer {other_token}"},
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    f"/api/checkout/{guest_code}/sync-payment-status",
                    headers={"Authorization": f"Bearer {owner_token}"},
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    "/api/checkout/TKTW-FOREIGN-002/sync-payment-status",
                    headers={"Authorization": f"Bearer {owner_token}"},
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    "/api/checkout/TKTW-FOREIGN-002/sync-payment-status",
                    headers={"Authorization": f"Bearer {admin_token}"},
                ).status_code,
                200,
            )

        # Production block: MIDTRANS_IS_PRODUCTION=True atau APP_ENV=production menolak admin sekalipun dengan 403
        self.app.config["MIDTRANS_IS_PRODUCTION"] = True
        self.assertEqual(
            self.client.post(
                "/api/checkout/TKTW-OWNED-001/sync-payment-status",
                headers={"Authorization": f"Bearer {admin_token}"},
            ).status_code,
            403,
        )
        self.app.config["MIDTRANS_IS_PRODUCTION"] = False
        self.app.config["APP_ENV"] = "production"
        self.assertEqual(
            self.client.post(
                "/api/checkout/TKTW-OWNED-001/sync-payment-status",
                headers={"Authorization": f"Bearer {admin_token}"},
            ).status_code,
            403,
        )
        self.app.config["APP_ENV"] = "testing"

    def test_sync_payment_status_pending_to_paid_via_mock_and_ignores_client_payload(self):
        _, admin_token = self._create_user_and_token("admin.mock@test.local", role="admin", phone="0811000010")
        resp, _ = self._create_pending_booking_via_checkout()
        booking_code = resp.get_json()["data"]["booking"]["booking_code"]

        # 1. Spoofed client payload ("paid"/"settlement") diabaikan jika Midtrans mengembalikan "pending"
        with patch(
            "app.modules.ticket.checkout_routes.urllib.request.urlopen",
            return_value=_DummyHTTPResponse(
                {
                    "status_code": "201",
                    "order_id": booking_code,
                    "gross_amount": "150000.00",
                    "transaction_status": "pending",
                    "payment_type": "bank_transfer",
                    "permata_va_number": "877000009999",
                },
                status=200,
            ),
        ):
            r_pending = self.client.post(
                f"/api/checkout/{booking_code}/sync-payment-status",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={"status": "paid", "transaction_status": "settlement"},
            )
        self.assertEqual(r_pending.status_code, 200)
        self.assertEqual(r_pending.get_json()["data"]["booking"]["status"], "pending_payment")

        # 2. Midtrans Get Status returns settlement -> booking & transaction menjadi paid/settlement
        with patch(
            "app.modules.ticket.checkout_routes.urllib.request.urlopen",
            return_value=_DummyHTTPResponse(
                {
                    "status_code": "200",
                    "order_id": booking_code,
                    "gross_amount": "150000.00",
                    "transaction_status": "settlement",
                    "fraud_status": "accept",
                    "payment_type": "bank_transfer",
                    "permata_va_number": "877000009999",
                },
                status=200,
            ),
        ):
            r_paid = self.client.post(
                f"/api/checkout/{booking_code}/sync-payment-status",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
        self.assertEqual(r_paid.status_code, 200)
        self.assertTrue(r_paid.get_json()["data"]["synced"])
        self.assertEqual(r_paid.get_json()["data"]["booking"]["status"], "paid")
        self.assertEqual(r_paid.get_json()["data"]["booking"]["payment_method"], "bank_transfer:permata")

        with self.app.app_context():
            first_paid_at = Booking.query.filter_by(booking_code=booking_code).first().paid_at

        # 3. Panggilan ulang (idempotent) dan status lama "pending" dari Midtrans tidak mengembalikan booking ke pending
        with patch(
            "app.modules.ticket.checkout_routes.urllib.request.urlopen",
            return_value=_DummyHTTPResponse(
                {
                    "status_code": "201",
                    "order_id": booking_code,
                    "gross_amount": "150000.00",
                    "transaction_status": "pending",
                    "payment_type": "bank_transfer",
                },
                status=200,
            ),
        ):
            r_stale = self.client.post(
                f"/api/checkout/{booking_code}/sync-payment-status",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
        self.assertEqual(r_stale.status_code, 200)
        self.assertFalse(r_stale.get_json()["data"]["synced"])

        with self.app.app_context():
            b = Booking.query.filter_by(booking_code=booking_code).first()
            self.assertEqual(b.status, "paid")
            self.assertEqual(b.paid_at, first_paid_at)
            self.assertEqual(Ticket.query.filter_by(booking_id=b.id).count(), 1)
            self.assertEqual(Ticket.query.filter_by(booking_id=b.id).first().status, "valid")
            self.assertEqual(TicketType.query.get(self.ticket_type_id).sold_count, 1)
            txn = Transaction.query.filter_by(midtrans_order_id=booking_code).first()
            self.assertEqual(txn.payment_status, "settlement")

    def test_sync_payment_status_timeout_returns_safe_504_without_key_leak(self):
        _, admin_token = self._create_user_and_token("admin.to@test.local", role="admin", phone="0811000011")
        resp, _ = self._create_pending_booking_via_checkout()
        booking_code = resp.get_json()["data"]["booking"]["booking_code"]

        with patch(
            "app.modules.ticket.checkout_routes.urllib.request.urlopen",
            side_effect=TimeoutError("timed out"),
        ):
            r_to = self.client.post(
                f"/api/checkout/{booking_code}/sync-payment-status",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
        self.assertEqual(r_to.status_code, 504)
        self.assertNotIn(self.SANDBOX_KEY, r_to.get_data(as_text=True))

    def test_webhook_out_of_order_and_refund_and_fraud_status(self):
        # 1. Fraud status challenge & deny + invalid format
        resp_f, _ = self._create_pending_booking_via_checkout()
        code_f = resp_f.get_json()["data"]["booking"]["booking_code"]

        # Non-numeric status_code -> 400
        self.assertEqual(
            self.client.post(
                "/api/checkout/payment/notification",
                json={
                    "order_id": code_f,
                    "status_code": "OK",
                    "gross_amount": "150000.00",
                    "transaction_status": "settlement",
                    "signature_key": "abc",
                },
            ).status_code,
            400,
        )

        # Capture with fraud_status=challenge -> stays pending_payment
        sig_chal = self._compute_signature(code_f, "201", "150000.00")
        self.assertEqual(
            self.client.post(
                "/api/checkout/payment/notification",
                json={
                    "order_id": code_f,
                    "status_code": "201",
                    "gross_amount": "150000.00",
                    "transaction_status": "capture",
                    "fraud_status": "challenge",
                    "payment_type": "credit_card",
                    "signature_key": sig_chal,
                },
            ).status_code,
            200,
        )
        with self.app.app_context():
            self.assertEqual(Booking.query.filter_by(booking_code=code_f).first().status, "pending_payment")

        # Capture with fraud_status=deny -> cancels booking & tickets, restores stock
        sig_deny = self._compute_signature(code_f, "202", "150000.00")
        self.assertEqual(
            self.client.post(
                "/api/checkout/payment/notification",
                json={
                    "order_id": code_f,
                    "status_code": "202",
                    "gross_amount": "150000.00",
                    "transaction_status": "capture",
                    "fraud_status": "deny",
                    "payment_type": "credit_card",
                    "signature_key": sig_deny,
                },
            ).status_code,
            200,
        )
        with self.app.app_context():
            bf = Booking.query.filter_by(booking_code=code_f).first()
            self.assertEqual(bf.status, "cancelled")
            self.assertEqual(Ticket.query.filter_by(booking_id=bf.id).first().status, "cancelled")
            self.assertEqual(TicketType.query.get(self.ticket_type_id).sold_count, 0)

        # 2. Out-of-order notifications after settlement & idempotent refund
        resp_s, _ = self._create_pending_booking_via_checkout()
        code_s = resp_s.get_json()["data"]["booking"]["booking_code"]
        sig_s = self._compute_signature(code_s, "200", "150000.00")
        self.assertEqual(
            self.client.post(
                "/api/checkout/payment/notification",
                json={
                    "order_id": code_s,
                    "status_code": "200",
                    "gross_amount": "150000.00",
                    "transaction_status": "settlement",
                    "fraud_status": "accept",
                    "payment_type": "bank_transfer",
                    "signature_key": sig_s,
                },
            ).status_code,
            200,
        )

        # Stale out-of-order pending/expire/cancel after settlement must NOT regress paid state
        for st in ["pending", "expire", "cancel", "deny"]:
            sig_st = self._compute_signature(code_s, "202", "150000.00")
            r_stale = self.client.post(
                "/api/checkout/payment/notification",
                json={
                    "order_id": code_s,
                    "status_code": "202",
                    "gross_amount": "150000.00",
                    "transaction_status": st,
                    "payment_type": "bank_transfer",
                    "signature_key": sig_st,
                },
            )
            self.assertEqual(r_stale.status_code, 200)

        with self.app.app_context():
            bs = Booking.query.filter_by(booking_code=code_s).first()
            self.assertEqual(bs.status, "paid")
            self.assertEqual(Ticket.query.filter_by(booking_id=bs.id).first().status, "valid")
            self.assertEqual(TicketType.query.get(self.ticket_type_id).sold_count, 1)
            self.assertEqual(
                Transaction.query.filter_by(midtrans_order_id=code_s).first().payment_status,
                "settlement",
            )

        # Refund posted twice -> booking cancelled, ticket cancelled, sold_count back to 0 (not -1)
        sig_ref = self._compute_signature(code_s, "200", "150000.00")
        ref_payload = {
            "order_id": code_s,
            "status_code": "200",
            "gross_amount": "150000.00",
            "transaction_status": "refund",
            "payment_type": "bank_transfer",
            "signature_key": sig_ref,
        }
        self.assertEqual(self.client.post("/api/checkout/payment/notification", json=ref_payload).status_code, 200)
        self.assertEqual(self.client.post("/api/checkout/payment/notification", json=ref_payload).status_code, 200)

        with self.app.app_context():
            br = Booking.query.filter_by(booking_code=code_s).first()
            self.assertEqual(br.status, "cancelled")
            self.assertEqual(Ticket.query.filter_by(booking_id=br.id).first().status, "cancelled")
            self.assertEqual(TicketType.query.get(self.ticket_type_id).sold_count, 0)
            self.assertEqual(
                Transaction.query.filter_by(midtrans_order_id=code_s).first().payment_status,
                "refund",
            )

    def test_snap_payload_includes_payment_finish_callbacks(self):
        self.app.config["FRONTEND_URL"] = "http://localhost:3000/"
        resp, captured = self._create_pending_booking_via_checkout("qris")
        self.assertEqual(resp.status_code, 201)
        booking_code = resp.get_json()["data"]["booking"]["booking_code"]

        expected_cb = f"http://localhost:3000/payment/finish?booking_code={booking_code}"
        snap_body = captured[0]["body"]
        self.assertIn("callbacks", snap_body)
        self.assertEqual(snap_body["callbacks"]["finish"], expected_cb)
        self.assertEqual(snap_body["callbacks"]["error"], expected_cb)
        self.assertEqual(snap_body["callbacks"]["pending"], expected_cb)
        self.assertNotIn("/officer", snap_body["callbacks"]["finish"])
        self.assertNotIn("/admin", snap_body["callbacks"]["finish"])

        # Custom FRONTEND_URL config respected
        self.app.config["FRONTEND_URL"] = "https://ticketwave.example.test/"
        resp2, captured2 = self._create_pending_booking_via_checkout("virtual_account")
        self.assertEqual(resp2.status_code, 201)
        booking_code2 = resp2.get_json()["data"]["booking"]["booking_code"]
        expected_cb2 = f"https://ticketwave.example.test/payment/finish?booking_code={booking_code2}"
        self.assertEqual(captured2[0]["body"]["callbacks"]["finish"], expected_cb2)

    def test_checkout_sets_user_id_when_authenticated_and_allows_guest(self):
        owner_id, owner_token = self._create_user_and_token("auth.buyer@test.local", role="user", phone="08120000999")

        def fake_urlopen(req, timeout=15):
            return _DummyHTTPResponse(
                {
                    "token": "snap-auth-token",
                    "redirect_url": "https://app.sandbox.midtrans.com/snap/v4/redirection/snap-auth-token",
                },
                status=201,
            )

        with patch("app.modules.ticket.checkout_routes.urllib.request.urlopen", side_effect=fake_urlopen):
            auth_resp = self.client.post(
                "/api/checkout",
                json={
                    "event_id": self.event_id,
                    "ticket_type_id": self.ticket_type_id,
                    "quantity": 1,
                    "buyer_name": "Auth Buyer",
                    "buyer_email": "auth.buyer@test.local",
                    "buyer_phone": "081200000999",
                    "payment_method": "qris",
                },
                headers={"Authorization": f"Bearer {owner_token}"},
            )
            guest_resp, _ = self._create_pending_booking_via_checkout("virtual_account")

        self.assertEqual(auth_resp.status_code, 201)
        self.assertEqual(guest_resp.status_code, 201)
        self.assertEqual(auth_resp.get_json()["data"]["booking"]["user_id"], owner_id)
        self.assertIsNone(guest_resp.get_json()["data"]["booking"]["user_id"])

    def test_fractional_phase_discount_consistency_across_catalog_detail_checkout_and_snap(self):
        with self.app.app_context():
            phase = TicketPhase(
                ticket_type_id=self.ticket_type_id,
                phase_name="Early Bird 12.5%",
                discount_percent=12.5,
                start_date=date(2026, 1, 1),
                end_date=date(2026, 12, 31),
            )
            db.session.add(phase)
            db.session.commit()

        # 150000 * (1 - 12.5/100) = 131250
        expected_unit_price = 131250
        expected_discount_amount = 18750
        expected_total_price = 262500

        catalog_resp = self.client.get("/api/public/events")
        self.assertEqual(catalog_resp.status_code, 200)
        catalog_events = catalog_resp.get_json()["data"]["items"]
        cat_ev = next(e for e in catalog_events if e["id"] == self.event_id)
        self.assertEqual(cat_ev["price_from"], expected_unit_price)

        detail_resp = self.client.get(f"/api/public/events/{self.event_id}")
        self.assertEqual(detail_resp.status_code, 200)
        detail_tt = detail_resp.get_json()["data"]["ticket_types"][0]
        self.assertEqual(detail_tt["final_price"], expected_unit_price)
        self.assertEqual(detail_tt["discount_amount"], expected_discount_amount)
        self.assertAlmostEqual(detail_tt["active_phase"]["discount_percent"], 12.5)

        captured = []

        def fake_urlopen(req, timeout=15):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _DummyHTTPResponse(
                {
                    "token": "snap-frac-token",
                    "redirect_url": "https://app.sandbox.midtrans.com/snap/v4/redirection/snap-frac-token",
                },
                status=201,
            )

        with patch("app.modules.ticket.checkout_routes.urllib.request.urlopen", side_effect=fake_urlopen):
            checkout_resp = self.client.post(
                "/api/checkout",
                json={
                    "event_id": self.event_id,
                    "ticket_type_id": self.ticket_type_id,
                    "quantity": 2,
                    "buyer_name": "Fractional Buyer",
                    "buyer_email": "frac@test.local",
                    "buyer_phone": "081200001234",
                    "payment_method": "virtual_account",
                },
            )

        self.assertEqual(checkout_resp.status_code, 201)
        booking_data = checkout_resp.get_json()["data"]["booking"]
        self.assertEqual(booking_data["unit_price"], expected_unit_price)
        self.assertEqual(booking_data["total_price"], expected_total_price)
        self.assertAlmostEqual(booking_data["discount_percent"], 12.5)
        self.assertEqual(captured[0]["transaction_details"]["gross_amount"], expected_total_price)
        self.assertEqual(captured[0]["item_details"][0]["price"], expected_unit_price)

    def test_booking_access_control_my_bookings_guest_verification_and_ticket_qr_lifecycle(self):
        owner_id, owner_token = self._create_user_and_token("owner.history@test.local", role="user", phone="081299990001")
        other_id, other_token = self._create_user_and_token("stranger@test.local", role="user", phone="081299990002")

        def fake_urlopen(req, timeout=15):
            return _DummyHTTPResponse(
                {
                    "token": "snap-life-token",
                    "redirect_url": "https://app.sandbox.midtrans.com/snap/v4/redirection/snap-life-token",
                },
                status=201,
            )

        with patch("app.modules.ticket.checkout_routes.urllib.request.urlopen", side_effect=fake_urlopen):
            user_checkout = self.client.post(
                "/api/checkout",
                json={
                    "event_id": self.event_id,
                    "ticket_type_id": self.ticket_type_id,
                    "quantity": 1,
                    "buyer_name": "History Buyer",
                    "buyer_email": "owner.history@test.local",
                    "buyer_phone": "081299990001",
                    "payment_method": "virtual_account",
                },
                headers={"Authorization": f"Bearer {owner_token}"},
            )
            guest_checkout, _ = self._create_pending_booking_via_checkout("virtual_account")

        self.assertEqual(user_checkout.status_code, 201)
        user_code = user_checkout.get_json()["data"]["booking"]["booking_code"]
        user_preview = user_checkout.get_json()["data"]["tickets_preview"][0]
        self.assertEqual(user_preview["status"], "pending")
        self.assertIsNone(user_preview["qr_token"])

        guest_data = guest_checkout.get_json()["data"]
        guest_code = guest_data["booking"]["booking_code"]
        guest_token = guest_data["guest_access_token"]

        # Unauthorized access blocked without data leak
        self.assertEqual(self.client.get(f"/api/checkout/{user_code}").status_code, 401)
        self.assertEqual(
            self.client.get(f"/api/checkout/{user_code}", headers={"Authorization": f"Bearer {other_token}"}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(f"/api/checkout/{user_code}/cancel", headers={"Authorization": f"Bearer {other_token}"}).status_code,
            403,
        )
        self.assertEqual(self.client.post(f"/api/checkout/{guest_code}/cancel").status_code, 401)

        # Guest email verification works & wrong email rejected
        wrong_email = self.client.get(
            f"/api/checkout/{guest_code}",
            headers={"X-Buyer-Email": "wrong@test.local"},
        )
        self.assertEqual(wrong_email.status_code, 403)
        right_email = self.client.get(
            f"/api/checkout/{guest_code}",
            headers={"X-Buyer-Email": "unit@test.local"},
        )
        self.assertEqual(right_email.status_code, 200)
        self.assertEqual(right_email.get_json()["data"]["guest_access_token"], guest_token)

        # Cross-device my-bookings lists only owner's booking
        my_unauth = self.client.get("/api/checkout/my-bookings")
        self.assertEqual(my_unauth.status_code, 401)
        my_owner = self.client.get("/api/checkout/my-bookings", headers={"Authorization": f"Bearer {owner_token}"})
        self.assertEqual(my_owner.status_code, 200)
        self.assertEqual(my_owner.get_json()["data"]["total"], 1)
        self.assertEqual(my_owner.get_json()["data"]["bookings"][0]["booking"]["booking_code"], user_code)
        self.assertIsNone(my_owner.get_json()["data"]["bookings"][0]["tickets"][0]["qr_token"])

        # Settlement activates QR token
        sig = self._compute_signature(user_code, "200", "150000.00")
        wh_resp = self.client.post(
            "/api/checkout/payment/notification",
            json={
                "order_id": user_code,
                "status_code": "200",
                "gross_amount": "150000.00",
                "signature_key": sig,
                "transaction_status": "settlement",
                "payment_type": "bank_transfer",
            },
        )
        self.assertEqual(wh_resp.status_code, 200)

        paid_detail = self.client.get(
            f"/api/checkout/{user_code}",
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        self.assertEqual(paid_detail.status_code, 200)
        paid_ticket = paid_detail.get_json()["data"]["tickets"][0]
        self.assertEqual(paid_ticket["status"], "valid")
        self.assertTrue(paid_ticket["is_qr_active"])
        self.assertIsNotNone(paid_ticket["qr_token"])

        # Finishing event hides active QR while preserving order & ticket history
        with self.app.app_context():
            ev = Event.query.get(self.event_id)
            ev.status = "finished"
            db.session.commit()

        finished_detail = self.client.get(
            f"/api/checkout/{user_code}",
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        self.assertEqual(finished_detail.status_code, 200)
        fin_data = finished_detail.get_json()["data"]
        self.assertEqual(fin_data["booking"]["status"], "paid")
        self.assertTrue(fin_data["tickets"][0]["is_event_ended"])
        self.assertFalse(fin_data["tickets"][0]["is_qr_active"])
        self.assertIsNone(fin_data["tickets"][0]["qr_token"])

    def test_booking_payment_eligibility_states_and_cancel_guards(self):
        owner_id, owner_token = self._create_user_and_token(
            "elig.buyer@test.local", role="user", phone="08127770001"
        )
        now_utc = datetime.utcnow()
        now_wib = datetime.now(timezone.utc).astimezone(WIB_TZ)
        start_time = (now_wib - timedelta(minutes=30)).time().replace(microsecond=0) if now_wib.hour >= 1 else time(0, 0)
        end_time = (
            (now_wib + timedelta(hours=3)).time().replace(microsecond=0)
            if now_wib.hour < 21
            else time(23, 59, 59)
        )
        past_end_time = (now_wib - timedelta(minutes=10)).time().replace(microsecond=0) if now_wib.hour >= 1 else time(0, 0)
        past_end_date = now_wib.date() if now_wib.hour >= 1 else (now_wib.date() - timedelta(days=1))

        with self.app.app_context():
            agency_id = Event.query.get(self.event_id).agency_id

            ev_started_active = Event(
                agency_id=agency_id,
                event_type="single",
                name="Started Not Ended Concert",
                artist_name="Active Artist",
                venue="Hall A",
                city="Jakarta",
                event_date=now_wib.date(),
                event_time=start_time,
                event_end_time=end_time,
                status="on_sale",
            )
            ev_finished = Event(
                agency_id=agency_id,
                event_type="single",
                name="Finished Status Concert",
                artist_name="Ended Artist",
                venue="Hall B",
                city="Bandung",
                event_date=now_wib.date() + timedelta(days=7),
                event_time=time(19, 0),
                event_end_time=time(22, 0),
                status="finished",
            )
            ev_ended_time = Event(
                agency_id=agency_id,
                event_type="single",
                name="Ended By Time Concert",
                artist_name="Past Artist",
                venue="Hall C",
                city="Surabaya",
                event_date=past_end_date,
                event_time=time(0, 0),
                event_end_time=past_end_time,
                status="on_sale",
            )
            db.session.add_all([ev_started_active, ev_finished, ev_ended_time])
            db.session.flush()

            tt_started = TicketType(event_id=ev_started_active.id, name="Reg A", base_price=100000, quota=50, sold_count=1)
            tt_finished = TicketType(event_id=ev_finished.id, name="Reg B", base_price=100000, quota=50, sold_count=2)
            tt_ended_time = TicketType(event_id=ev_ended_time.id, name="Reg C", base_price=100000, quota=50, sold_count=2)
            db.session.add_all([tt_started, tt_finished, tt_ended_time])
            db.session.flush()

            snap_url = "https://app.sandbox.midtrans.com/snap/v4/redirection/snap-elig-token"
            b_pend_started = Booking(
                booking_code="TKTW-ELIG-PEND",
                user_id=owner_id,
                event_id=ev_started_active.id,
                ticket_type_id=tt_started.id,
                quantity=1,
                unit_price=100000,
                discount_percent=0,
                total_price=100000,
                buyer_name="Elig Buyer",
                buyer_email="elig.buyer@test.local",
                buyer_phone="08127770001",
                payment_method="virtual_account",
                payment_url=snap_url,
                status="pending_payment",
                expired_at=now_utc + timedelta(minutes=20),
            )
            b_exp_active = Booking(
                booking_code="TKTW-ELIG-EXP",
                user_id=owner_id,
                event_id=self.event_id,
                ticket_type_id=self.ticket_type_id,
                quantity=1,
                unit_price=150000,
                discount_percent=0,
                total_price=150000,
                buyer_name="Elig Buyer",
                buyer_email="elig.buyer@test.local",
                buyer_phone="08127770001",
                payment_method="virtual_account",
                payment_url=snap_url,
                status="pending_payment",
                expired_at=now_utc - timedelta(minutes=10),
            )
            b_ended_valid = Booking(
                booking_code="TKTW-ELIG-END",
                user_id=owner_id,
                event_id=ev_finished.id,
                ticket_type_id=tt_finished.id,
                quantity=1,
                unit_price=100000,
                discount_percent=0,
                total_price=100000,
                buyer_name="Elig Buyer",
                buyer_email="elig.buyer@test.local",
                buyer_phone="08127770001",
                payment_method="virtual_account",
                payment_url=snap_url,
                status="pending_payment",
                expired_at=now_utc + timedelta(minutes=20),
            )
            b_both_pending = Booking(
                booking_code="TKTW-ELIG-BOTH1",
                user_id=owner_id,
                event_id=ev_ended_time.id,
                ticket_type_id=tt_ended_time.id,
                quantity=1,
                unit_price=100000,
                discount_percent=0,
                total_price=100000,
                buyer_name="Elig Buyer",
                buyer_email="elig.buyer@test.local",
                buyer_phone="08127770001",
                payment_method="virtual_account",
                payment_url=snap_url,
                status="pending_payment",
                expired_at=now_utc - timedelta(minutes=20),
            )
            b_both_expired = Booking(
                booking_code="TKTW-ELIG-BOTH2",
                user_id=owner_id,
                event_id=ev_ended_time.id,
                ticket_type_id=tt_ended_time.id,
                quantity=1,
                unit_price=100000,
                discount_percent=0,
                total_price=100000,
                buyer_name="Elig Buyer",
                buyer_email="elig.buyer@test.local",
                buyer_phone="08127770001",
                payment_method="virtual_account",
                payment_url=snap_url,
                status="expired",
                expired_at=now_utc - timedelta(minutes=20),
            )
            b_paid_finished = Booking(
                booking_code="TKTW-ELIG-PAIDEND",
                user_id=owner_id,
                event_id=ev_finished.id,
                ticket_type_id=tt_finished.id,
                quantity=1,
                unit_price=100000,
                discount_percent=0,
                total_price=100000,
                buyer_name="Elig Buyer",
                buyer_email="elig.buyer@test.local",
                buyer_phone="08127770001",
                payment_method="bank_transfer:permata",
                payment_url=snap_url,
                status="paid",
                expired_at=now_utc - timedelta(hours=1),
                paid_at=now_utc - timedelta(hours=2),
            )
            db.session.add_all([b_pend_started, b_exp_active, b_ended_valid, b_both_pending, b_both_expired, b_paid_finished])
            db.session.flush()

            for bk in [b_pend_started, b_exp_active, b_ended_valid, b_both_pending, b_both_expired, b_paid_finished]:
                tk = Ticket(
                    booking_id=bk.id,
                    ticket_code=Ticket.generate_ticket_code(),
                    qr_token=Ticket.generate_qr_token(),
                    status="valid" if bk.status == "paid" else "pending",
                )
                db.session.add(tk)
            db.session.commit()

        auth_headers = {"Authorization": f"Bearer {owner_token}"}

        # 1. Start time passed in WIB while event_end_time has NOT passed -> still pending_payment & payable
        r_pend = self.client.get("/api/checkout/TKTW-ELIG-PEND", headers=auth_headers)
        self.assertEqual(r_pend.status_code, 200)
        d_pend = r_pend.get_json()["data"]
        self.assertEqual(d_pend["booking"]["effective_payment_status"], "pending_payment")
        self.assertTrue(d_pend["booking"]["can_pay"])
        self.assertTrue(d_pend["booking"]["can_cancel"])
        self.assertIsNotNone(d_pend["booking"]["payment_url"])
        self.assertFalse(d_pend["event"]["is_event_ended"])

        # 2. Past expired_at on active event -> GET strictly read-only, payment_url suppressed, cancel rejected
        r_exp = self.client.get("/api/checkout/TKTW-ELIG-EXP", headers=auth_headers)
        self.assertEqual(r_exp.status_code, 200)
        d_exp = r_exp.get_json()["data"]["booking"]
        self.assertEqual(d_exp["status"], "pending_payment")
        self.assertEqual(d_exp["effective_payment_status"], "expired")
        self.assertFalse(d_exp["can_pay"])
        self.assertFalse(d_exp["can_cancel"])
        self.assertIsNone(d_exp["payment_url"])
        c_exp = self.client.post("/api/checkout/TKTW-ELIG-EXP/cancel", headers=auth_headers)
        self.assertEqual(c_exp.status_code, 400)
        with self.app.app_context():
            self.assertEqual(Booking.query.filter_by(booking_code="TKTW-ELIG-EXP").first().status, "pending_payment")

        # 3. Finished event + valid expired_at -> event_ended, payment_url suppressed, cancel rejected
        r_end = self.client.get("/api/checkout/TKTW-ELIG-END", headers=auth_headers)
        self.assertEqual(r_end.status_code, 200)
        d_end = r_end.get_json()["data"]["booking"]
        self.assertEqual(d_end["effective_payment_status"], "event_ended")
        self.assertFalse(d_end["can_pay"])
        self.assertFalse(d_end["can_cancel"])
        self.assertIsNone(d_end["payment_url"])
        self.assertEqual(self.client.post("/api/checkout/TKTW-ELIG-END/cancel", headers=auth_headers).status_code, 400)

        # 4. Both expired AND event ended -> event_ended takes priority over expired (both DB pending_payment & expired)
        for code in ["TKTW-ELIG-BOTH1", "TKTW-ELIG-BOTH2"]:
            r_both = self.client.get(f"/api/checkout/{code}", headers=auth_headers)
            self.assertEqual(r_both.status_code, 200)
            d_both = r_both.get_json()["data"]["booking"]
            self.assertEqual(d_both["effective_payment_status"], "event_ended")
            self.assertIsNone(d_both["payment_url"])
            self.assertFalse(d_both["can_pay"])
            self.assertFalse(d_both["can_cancel"])

        # 5. Paid + finished event -> stays paid, payment_url suppressed, ticket is_event_ended=True, cancel rejected
        r_paid = self.client.get("/api/checkout/TKTW-ELIG-PAIDEND", headers=auth_headers)
        self.assertEqual(r_paid.status_code, 200)
        d_paid = r_paid.get_json()["data"]
        self.assertEqual(d_paid["booking"]["status"], "paid")
        self.assertEqual(d_paid["booking"]["effective_payment_status"], "paid")
        self.assertFalse(d_paid["booking"]["can_pay"])
        self.assertFalse(d_paid["booking"]["can_cancel"])
        self.assertIsNone(d_paid["booking"]["payment_url"])
        self.assertTrue(d_paid["tickets"][0]["is_event_ended"])
        self.assertEqual(self.client.post("/api/checkout/TKTW-ELIG-PAIDEND/cancel", headers=auth_headers).status_code, 400)
        with self.app.app_context():
            self.assertEqual(Booking.query.filter_by(booking_code="TKTW-ELIG-PAIDEND").first().status, "paid")

        # Confirm /my-bookings carries exact same effective_payment_status metadata
        r_my = self.client.get("/api/checkout/my-bookings", headers=auth_headers)
        self.assertEqual(r_my.status_code, 200)
        by_code = {item["booking"]["booking_code"]: item["booking"] for item in r_my.get_json()["data"]["bookings"]}
        self.assertEqual(by_code["TKTW-ELIG-PEND"]["effective_payment_status"], "pending_payment")
        self.assertEqual(by_code["TKTW-ELIG-EXP"]["effective_payment_status"], "expired")
        self.assertEqual(by_code["TKTW-ELIG-END"]["effective_payment_status"], "event_ended")
        self.assertEqual(by_code["TKTW-ELIG-BOTH1"]["effective_payment_status"], "event_ended")
        self.assertEqual(by_code["TKTW-ELIG-BOTH2"]["effective_payment_status"], "event_ended")
        self.assertEqual(by_code["TKTW-ELIG-PAIDEND"]["effective_payment_status"], "paid")

    def test_late_settlement_blocked_for_ineligible_bookings_and_on_time_payment_honored(self):
        # 1. Expired unpaid booking + settlement webhook without pre-expiry timestamp -> blocked & expired
        r1, _ = self._create_pending_booking_via_checkout()
        code_late_exp = r1.get_json()["data"]["booking"]["booking_code"]
        with self.app.app_context():
            b = Booking.query.filter_by(booking_code=code_late_exp).first()
            b.expired_at = datetime.utcnow() - timedelta(minutes=15)
            db.session.commit()

        sig1 = self._compute_signature(code_late_exp, "200", "150000.00")
        wh1 = self.client.post(
            "/api/checkout/payment/notification",
            json={
                "order_id": code_late_exp,
                "status_code": "200",
                "gross_amount": "150000.00",
                "transaction_status": "settlement",
                "fraud_status": "accept",
                "payment_type": "bank_transfer",
                "signature_key": sig1,
            },
        )
        self.assertEqual(wh1.status_code, 200)
        with self.app.app_context():
            b1 = Booking.query.filter_by(booking_code=code_late_exp).first()
            self.assertEqual(b1.status, "expired")
            self.assertIsNone(b1.paid_at)
            self.assertEqual(TicketType.query.get(self.ticket_type_id).sold_count, 0)

        # 2. Expired pending_payment booking + settlement_time strictly BEFORE expired_at -> honored as paid
        r2, _ = self._create_pending_booking_via_checkout()
        code_ontime = r2.get_json()["data"]["booking"]["booking_code"]
        with self.app.app_context():
            now_utc = datetime.utcnow()
            b2 = Booking.query.filter_by(booking_code=code_ontime).first()
            b2.expired_at = now_utc - timedelta(minutes=5)
            paid_before_wib = (now_utc - timedelta(minutes=10)).replace(tzinfo=timezone.utc).astimezone(WIB_TZ)
            settlement_str = paid_before_wib.strftime("%Y-%m-%d %H:%M:%S")
            db.session.commit()

        sig2 = self._compute_signature(code_ontime, "200", "150000.00")
        wh2 = self.client.post(
            "/api/checkout/payment/notification",
            json={
                "order_id": code_ontime,
                "status_code": "200",
                "gross_amount": "150000.00",
                "transaction_status": "settlement",
                "fraud_status": "accept",
                "payment_type": "qris",
                "settlement_time": settlement_str,
                "signature_key": sig2,
            },
        )
        self.assertEqual(wh2.status_code, 200)
        with self.app.app_context():
            b2_after = Booking.query.filter_by(booking_code=code_ontime).first()
            self.assertEqual(b2_after.status, "paid")
            self.assertIsNotNone(b2_after.paid_at)

        # 3. Event-ended unpaid booking + settlement webhook -> NOT marked paid, already paid booking stays paid
        r3, _ = self._create_pending_booking_via_checkout()
        code_ended = r3.get_json()["data"]["booking"]["booking_code"]
        with self.app.app_context():
            ev = Event.query.get(self.event_id)
            ev.status = "finished"
            db.session.commit()
            prev_paid_at = Booking.query.filter_by(booking_code=code_ontime).first().paid_at

        sig3 = self._compute_signature(code_ended, "200", "150000.00")
        self.assertEqual(
            self.client.post(
                "/api/checkout/payment/notification",
                json={
                    "order_id": code_ended,
                    "status_code": "200",
                    "gross_amount": "150000.00",
                    "transaction_status": "settlement",
                    "fraud_status": "accept",
                    "payment_type": "qris",
                    "signature_key": sig3,
                },
            ).status_code,
            200,
        )
        # Stale expire notification on already-paid booking after event finished -> paid preserved!
        sig_stale_exp = self._compute_signature(code_ontime, "202", "150000.00")
        self.assertEqual(
            self.client.post(
                "/api/checkout/payment/notification",
                json={
                    "order_id": code_ontime,
                    "status_code": "202",
                    "gross_amount": "150000.00",
                    "transaction_status": "expire",
                    "payment_type": "qris",
                    "signature_key": sig_stale_exp,
                },
            ).status_code,
            200,
        )
        with self.app.app_context():
            b3 = Booking.query.filter_by(booking_code=code_ended).first()
            self.assertEqual(b3.status, "pending_payment")
            self.assertIsNone(b3.paid_at)
            b_paid = Booking.query.filter_by(booking_code=code_ontime).first()
            self.assertEqual(b_paid.status, "paid")
            self.assertEqual(b_paid.paid_at, prev_paid_at)

    def test_mobile_return_url_and_payment_return_bridge_security(self):
        self.app.config["FRONTEND_URL"] = "http://localhost:3000"
        captured = []

        def fake_urlopen(req, timeout=15):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _DummyHTTPResponse(
                {
                    "token": "snap-mobile-cb-tok",
                    "redirect_url": "https://app.sandbox.midtrans.com/snap/v4/redirection/snap-mobile-cb-tok",
                },
                status=201,
            )

        with patch("app.modules.ticket.checkout_routes.urllib.request.urlopen", side_effect=fake_urlopen):
            # 1) Native Expo Go deep link -> routed via reachable backend /api/checkout/payment/return bridge
            res_native = self.client.post(
                "/api/checkout",
                base_url="http://10.0.2.2:5000",
                json={
                    "event_id": self.event_id,
                    "ticket_type_id": self.ticket_type_id,
                    "quantity": 1,
                    "buyer_name": "Mobile Native Buyer",
                    "buyer_email": "mobile.native@example.com",
                    "buyer_phone": "081200001122",
                    "payment_method": "qris",
                    "return_url": "exp://192.168.1.4:8081/--/payment/finish",
                },
            )
            self.assertEqual(res_native.status_code, 201)
            code_native = res_native.get_json()["data"]["booking"]["booking_code"]
            cb_native = captured[-1]["callbacks"]["finish"]
            self.assertTrue(
                cb_native.startswith("http://10.0.2.2:5000/api/checkout/payment/return?"),
                cb_native,
            )
            self.assertIn(f"booking_code={code_native}", cb_native)
            self.assertIn("app_url=exp%3A%2F%2F192.168.1.4%3A8081", cb_native)

            # 2) Expo Web localhost:8081 return_url -> directly used as callback
            res_web = self.client.post(
                "/api/checkout",
                json={
                    "event_id": self.event_id,
                    "ticket_type_id": self.ticket_type_id,
                    "quantity": 1,
                    "buyer_name": "Expo Web Buyer",
                    "buyer_email": "expo.web@example.com",
                    "buyer_phone": "081200001123",
                    "payment_method": "virtual_account",
                    "return_url": "http://localhost:8081/payment/finish",
                },
            )
            self.assertEqual(res_web.status_code, 201)
            code_web = res_web.get_json()["data"]["booking"]["booking_code"]
            self.assertEqual(
                captured[-1]["callbacks"]["finish"],
                f"http://localhost:8081/payment/finish?booking_code={code_web}",
            )

            # 3) Untrusted external open-redirect return_url -> safely falls back to FRONTEND_URL
            res_evil = self.client.post(
                "/api/checkout",
                json={
                    "event_id": self.event_id,
                    "ticket_type_id": self.ticket_type_id,
                    "quantity": 1,
                    "buyer_name": "Evil Redirect Buyer",
                    "buyer_email": "evil.cb@example.com",
                    "buyer_phone": "081200001124",
                    "payment_method": "qris",
                    "return_url": "https://evil.example.com/phish",
                },
            )
            self.assertEqual(res_evil.status_code, 201)
            code_evil = res_evil.get_json()["data"]["booking"]["booking_code"]
            self.assertEqual(
                captured[-1]["callbacks"]["finish"],
                f"http://localhost:3000/payment/finish?booking_code={code_evil}",
            )

        # 4) GET /api/checkout/payment/return returns 200 HTML with safe app link and never mutates booking status
        bridge_res = self.client.get(
            f"/api/checkout/payment/return?booking_code={code_native}"
            f"&app_url=exp%3A%2F%2F192.168.1.4%3A8081%2F--%2Fpayment%2Ffinish"
            f"&transaction_status=settlement"
        )
        self.assertEqual(bridge_res.status_code, 200)
        body = bridge_res.get_data(as_text=True)
        self.assertIn(code_native, body)
        self.assertIn("exp://192.168.1.4:8081/--/payment/finish", body)
        with self.app.app_context():
            b_still_pending = Booking.query.filter_by(booking_code=code_native).first()
            self.assertEqual(b_still_pending.status, "pending_payment")

        # 5) Bridge ignores unsafe javascript: or external app_url
        bridge_evil = self.client.get(
            f"/api/checkout/payment/return?booking_code={code_native}&app_url=javascript:alert(1)"
        )
        self.assertEqual(bridge_evil.status_code, 200)
        self.assertNotIn("javascript:alert", bridge_evil.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
