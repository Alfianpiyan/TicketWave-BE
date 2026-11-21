from datetime import date, datetime, time, timedelta
import unittest

from flask_jwt_extended import create_access_token

from app import create_app
from app.config.extensions import db
from app.models.agency import Agency
from app.models.booking import Booking
from app.models.event import Event
from app.models.ticket import Ticket
from app.models.ticket_type import TicketType
from app.models.user import User


class OfficerScanRoutesTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app("testing")
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

        with self.app.app_context():
            db.create_all()

            user_regular = User(
                name="Regular Buyer",
                email="regular.scan@test.local",
                role="user",
                email_verified=True,
            )
            user_regular.set_password("SecretTest123!")

            user_officer = User(
                name="Gate Officer Satu",
                email="officer.scan@test.local",
                role="officer",
                email_verified=True,
            )
            user_officer.set_password("SecretTest123!")

            user_admin = User(
                name="Admin Scanner",
                email="admin.scan@test.local",
                role="admin",
                email_verified=True,
            )
            user_admin.set_password("SecretTest123!")

            agency = Agency(
                name="Scan Agency",
                pic_name="PIC Scan",
                email="agency.scan@test.local",
                phone="081200000010",
            )
            db.session.add_all([user_regular, user_officer, user_admin, agency])
            db.session.flush()

            event = Event(
                agency_id=agency.id,
                event_type="single",
                name="Unit Scan Concert",
                artist_name="Unit Artist",
                venue="Tennis Indoor",
                city="Jakarta",
                event_date=date(2026, 12, 25),
                event_time=time(20, 0),
                status="on_sale",
            )
            db.session.add(event)
            db.session.flush()

            tt = TicketType(
                event_id=event.id,
                name="VIP Pass",
                base_price=500000,
                quota=100,
                sold_count=4,
            )
            db.session.add(tt)
            db.session.flush()

            now = datetime.utcnow()

            # 1. Paid valid booking/ticket
            b_paid = Booking(
                booking_code="TKTW-UNIT-PAID-001",
                user_id=user_regular.id,
                event_id=event.id,
                ticket_type_id=tt.id,
                quantity=1,
                unit_price=500000,
                discount_percent=0,
                total_price=500000,
                buyer_name="Peserta Paid",
                buyer_email="paid@test.local",
                buyer_phone="081200000011",
                payment_method="bank_transfer:permata",
                status="paid",
                expired_at=now + timedelta(minutes=15),
                paid_at=now,
            )
            # 2. Pending payment booking/ticket
            b_pending = Booking(
                booking_code="TKTW-UNIT-PEND-002",
                user_id=user_regular.id,
                event_id=event.id,
                ticket_type_id=tt.id,
                quantity=1,
                unit_price=500000,
                discount_percent=0,
                total_price=500000,
                buyer_name="Peserta Pending",
                buyer_email="pending@test.local",
                buyer_phone="081200000012",
                payment_method="virtual_account",
                status="pending_payment",
                expired_at=now + timedelta(minutes=15),
            )
            # 3. Cancelled booking/ticket
            b_cancel = Booking(
                booking_code="TKTW-UNIT-CANC-003",
                user_id=user_regular.id,
                event_id=event.id,
                ticket_type_id=tt.id,
                quantity=1,
                unit_price=500000,
                discount_percent=0,
                total_price=500000,
                buyer_name="Peserta Cancel",
                buyer_email="cancel@test.local",
                buyer_phone="081200000013",
                status="cancelled",
                expired_at=now + timedelta(minutes=15),
            )
            # 4. Expired booking/ticket
            b_expired = Booking(
                booking_code="TKTW-UNIT-EXP-004",
                user_id=user_regular.id,
                event_id=event.id,
                ticket_type_id=tt.id,
                quantity=1,
                unit_price=500000,
                discount_percent=0,
                total_price=500000,
                buyer_name="Peserta Expired",
                buyer_email="expired@test.local",
                buyer_phone="081200000014",
                status="expired",
                expired_at=now - timedelta(minutes=5),
            )
            db.session.add_all([b_paid, b_pending, b_cancel, b_expired])
            db.session.flush()

            t_paid = Ticket(
                booking_id=b_paid.id,
                ticket_code="TKT-PAID0001",
                qr_token="unit_paid_qr_token_secret_0001",
                status="valid",
            )
            t_pending = Ticket(
                booking_id=b_pending.id,
                ticket_code="TKT-PEND0002",
                qr_token="unit_pending_qr_token_secret_0002",
                status="valid",
            )
            t_cancel = Ticket(
                booking_id=b_cancel.id,
                ticket_code="TKT-CANC0003",
                qr_token="unit_cancel_qr_token_secret_0003",
                status="cancelled",
            )
            t_expired = Ticket(
                booking_id=b_expired.id,
                ticket_code="TKT-EXPI0004",
                qr_token="unit_expired_qr_token_secret_0004",
                status="valid",
            )
            db.session.add_all([t_paid, t_pending, t_cancel, t_expired])
            db.session.commit()

            self.user_token = create_access_token(identity=str(user_regular.id))
            self.officer_token = create_access_token(identity=str(user_officer.id))
            self.admin_token = create_access_token(identity=str(user_admin.id))
            self.officer_id = user_officer.id
            self.paid_ticket_code = t_paid.ticket_code
            self.paid_qr_token = t_paid.qr_token
            self.pending_qr_token = t_pending.qr_token
            self.cancel_qr_token = t_cancel.qr_token
            self.expired_qr_token = t_expired.qr_token

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def _auth_header(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_scan_routes_registered_in_url_map(self):
        rules = {r.rule for r in self.app.url_map.iter_rules()}
        self.assertIn("/api/scan/stats", rules)
        self.assertIn("/api/scan/history", rules)
        self.assertIn("/api/scan/validate", rules)
        self.assertIn("/api/scan/check-in", rules)

    def test_auth_and_role_guards_on_all_scan_endpoints(self):
        endpoints = [
            ("GET", "/api/scan/stats", None),
            ("GET", "/api/scan/history", None),
            ("POST", "/api/scan/validate", {"code": self.paid_qr_token}),
            ("POST", "/api/scan/check-in", {"code": self.paid_ticket_code}),
        ]
        for method, path, body in endpoints:
            resp_no_auth = self.client.open(path, method=method, json=body)
            self.assertEqual(resp_no_auth.status_code, 401, f"{method} {path} without auth")

            resp_user = self.client.open(
                path,
                method=method,
                json=body,
                headers=self._auth_header(self.user_token),
            )
            self.assertEqual(resp_user.status_code, 403, f"{method} {path} for regular user")

        resp_admin_stats = self.client.get(
            "/api/scan/stats", headers=self._auth_header(self.admin_token)
        )
        self.assertEqual(resp_admin_stats.status_code, 200)

    def test_validate_read_only_and_supports_qr_token_and_ticket_code(self):
        # Validate via qr_token
        resp_qr = self.client.post(
            "/api/scan/validate",
            json={"code": self.paid_qr_token},
            headers=self._auth_header(self.officer_token),
        )
        self.assertEqual(resp_qr.status_code, 200)
        body_qr = resp_qr.get_json()
        self.assertTrue(body_qr["success"])
        self.assertEqual(body_qr["data"]["status"], "VALID")
        self.assertEqual(body_qr["data"]["ticket"]["ticket_code"], self.paid_ticket_code)
        self.assertNotIn("qr_token", body_qr["data"]["ticket"])
        self.assertNotIn(self.paid_qr_token, str(body_qr))

        # Validate via lowercase ticket_code (read-only still valid)
        resp_code = self.client.post(
            "/api/scan/validate",
            json={"code": self.paid_ticket_code.lower()},
            headers=self._auth_header(self.officer_token),
        )
        self.assertEqual(resp_code.status_code, 200)
        self.assertEqual(resp_code.get_json()["data"]["status"], "VALID")

        with self.app.app_context():
            t = Ticket.query.filter_by(ticket_code=self.paid_ticket_code).first()
            self.assertEqual(t.status, "valid")
            self.assertIsNone(t.checked_in_at)

    def test_validate_and_checkin_reject_unpaid_expired_cancelled_and_invalid(self):
        headers = self._auth_header(self.officer_token)

        # Unpaid
        r_pend_val = self.client.post("/api/scan/validate", json={"code": self.pending_qr_token}, headers=headers)
        self.assertEqual(r_pend_val.status_code, 400)
        self.assertEqual(r_pend_val.get_json()["errors"]["status"], "TIDAK VALID")
        r_pend_in = self.client.post("/api/scan/check-in", json={"code": self.pending_qr_token}, headers=headers)
        self.assertEqual(r_pend_in.status_code, 400)

        # Expired
        r_exp_val = self.client.post("/api/scan/validate", json={"code": self.expired_qr_token}, headers=headers)
        self.assertEqual(r_exp_val.status_code, 400)
        self.assertEqual(r_exp_val.get_json()["errors"]["status"], "TIDAK VALID")
        r_exp_in = self.client.post("/api/scan/check-in", json={"code": self.expired_qr_token}, headers=headers)
        self.assertEqual(r_exp_in.status_code, 400)

        # Cancelled
        r_canc_val = self.client.post("/api/scan/validate", json={"code": self.cancel_qr_token}, headers=headers)
        self.assertEqual(r_canc_val.status_code, 200)
        self.assertEqual(r_canc_val.get_json()["data"]["status"], "DIBATALKAN")
        r_canc_in = self.client.post("/api/scan/check-in", json={"code": self.cancel_qr_token}, headers=headers)
        self.assertEqual(r_canc_in.status_code, 400)
        self.assertEqual(r_canc_in.get_json()["errors"]["status"], "TIDAK VALID")

        # Random unknown
        r_missing = self.client.post("/api/scan/validate", json={"code": "RANDOM-UNKNOWN-999"}, headers=headers)
        self.assertEqual(r_missing.status_code, 404)
        self.assertEqual(r_missing.get_json()["errors"]["status"], "TIDAK VALID")

        # Malformed payloads (must never 500)
        for bad_json in ({}, {"code": ""}, {"code": "   "}, {"code": 12345}, {"code": "abc\x00def"}):
            r_bad = self.client.post("/api/scan/validate", json=bad_json, headers=headers)
            self.assertEqual(r_bad.status_code, 400)
            self.assertEqual(r_bad.get_json()["errors"]["status"], "TIDAK VALID")

    def test_checkin_atomic_once_updates_stats_and_history_and_blocks_duplicate(self):
        headers = self._auth_header(self.officer_token)

        stats_before = self.client.get("/api/scan/stats", headers=headers).get_json()["data"]
        self.assertEqual(stats_before["success_count"], 0)
        self.assertEqual(stats_before["gate_quota"], 1)

        # First check-in succeeds
        r_in_1 = self.client.post(
            "/api/scan/check-in",
            json={"code": self.paid_qr_token},
            headers=headers,
        )
        self.assertEqual(r_in_1.status_code, 200)
        data_1 = r_in_1.get_json()["data"]
        self.assertEqual(data_1["status"], "CHECK-IN SELESAI")
        self.assertEqual(data_1["ticket_code"], self.paid_ticket_code)
        self.assertIsNotNone(data_1["checked_in_at"])
        self.assertEqual(data_1["checked_in_by"], "Gate Officer Satu")

        # Second validate -> 409 SUDAH DIGUNAKAN
        r_val_2 = self.client.post(
            "/api/scan/validate",
            json={"code": self.paid_qr_token},
            headers=headers,
        )
        self.assertEqual(r_val_2.status_code, 409)
        err_val_2 = r_val_2.get_json()["errors"]
        self.assertEqual(err_val_2["status"], "SUDAH DIGUNAKAN")
        self.assertEqual(err_val_2["first_checked_in_by"], "Gate Officer Satu")
        self.assertIsNotNone(err_val_2["first_checked_in_at"])

        # Second check-in -> 409 SUDAH DIGUNAKAN
        r_in_2 = self.client.post(
            "/api/scan/check-in",
            json={"code": self.paid_ticket_code},
            headers=headers,
        )
        self.assertEqual(r_in_2.status_code, 409)
        self.assertEqual(r_in_2.get_json()["errors"]["status"], "SUDAH DIGUNAKAN")

        # Stats incremented strictly once
        stats_after = self.client.get("/api/scan/stats", headers=headers).get_json()["data"]
        self.assertEqual(stats_after["success_count"], 1)
        self.assertEqual(stats_after["gate_quota"], 1)

        # History contains record with string id and NO qr_token
        hist = self.client.get("/api/scan/history", headers=headers)
        self.assertEqual(hist.status_code, 200)
        items = hist.get_json()["data"]
        self.assertEqual(len(items), 1)
        self.assertIsInstance(items[0]["id"], str)
        self.assertEqual(items[0]["ticket_code"], self.paid_ticket_code)
        self.assertEqual(items[0]["officer_name"], "Gate Officer Satu")
        self.assertNotIn("qr_token", items[0])
        self.assertNotIn(self.paid_qr_token, str(items[0]))

        with self.app.app_context():
            t = Ticket.query.filter_by(ticket_code=self.paid_ticket_code).first()
            self.assertEqual(t.status, "used")
            self.assertEqual(t.checked_in_by, self.officer_id)
            self.assertIsNotNone(t.checked_in_at)

    def test_unpaid_pending_and_finished_archived_and_ended_single_event_rejected_without_mutation(self):
        headers = {"Authorization": f"Bearer {self.officer_token}"}
        wib_now = datetime.utcnow() + timedelta(hours=7)

        with self.app.app_context():
            # Create single event whose event_end_time already passed today
            agency = Agency.query.first()
            past_end_dt = wib_now - timedelta(minutes=15)
            ended_ev = Event(
                agency_id=agency.id,
                event_type="single",
                name="Ended Today Concert",
                artist_name="Ended Artist",
                venue="Hall B",
                city="Jakarta",
                event_date=past_end_dt.date(),
                event_time=(past_end_dt - timedelta(hours=2)).time().replace(second=0, microsecond=0),
                event_end_time=past_end_dt.time().replace(second=0, microsecond=0),
                status="on_sale",
            )
            db.session.add(ended_ev)
            db.session.flush()
            tt_ended = TicketType(event_id=ended_ev.id, name="VIP", base_price=300000, quota=10, sold_count=1)
            db.session.add(tt_ended)
            db.session.flush()
            regular_user = User.query.filter_by(role="user").first()
            b_ended = Booking(
                booking_code="TKTW-ENDED-001",
                user_id=regular_user.id if regular_user else None,
                event_id=ended_ev.id,
                ticket_type_id=tt_ended.id,
                quantity=1,
                unit_price=300000,
                discount_percent=0,
                total_price=300000,
                buyer_name="Buyer",
                buyer_email="buyer@test.local",
                buyer_phone="081200000099",
                status="paid",
                expired_at=datetime.utcnow() + timedelta(minutes=15),
            )
            db.session.add(b_ended)
            db.session.flush()
            t_ended = Ticket(
                booking_id=b_ended.id,
                ticket_code="TKT-ENDED-01",
                qr_token="QR-ENDED-TOKEN-01",
                status="valid",
            )
            # Also a pending ticket with status='pending' explicitly
            b_pending = Booking.query.filter_by(booking_code="TKTW-UNIT-PEND-002").first()
            t_pending_strict = Ticket(
                booking_id=b_pending.id,
                ticket_code="TKT-STRICT-PEND",
                qr_token="QR-STRICT-PEND-01",
                status="pending",
            )
            db.session.add_all([t_ended, t_pending_strict])
            db.session.commit()

        # 1. Strict unpaid status='pending' rejected on both validate & check-in without mutation
        self.assertEqual(
            self.client.post("/api/scan/validate", json={"code": "QR-STRICT-PEND-01"}, headers=headers).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/api/scan/check-in", json={"code": "QR-STRICT-PEND-01"}, headers=headers).status_code,
            400,
        )

        # 2. Event past event_end_time rejected on validate & check-in
        r_ended_val = self.client.post("/api/scan/validate", json={"code": "QR-ENDED-TOKEN-01"}, headers=headers)
        r_ended_in = self.client.post("/api/scan/check-in", json={"code": "TKT-ENDED-01"}, headers=headers)
        self.assertEqual(r_ended_val.status_code, 400)
        self.assertEqual(r_ended_in.status_code, 400)
        self.assertEqual(r_ended_in.get_json()["errors"]["reason"], "EVENT_ENDED")

        # 3. Active event set to 'finished' then 'archived' rejected without mutation
        with self.app.app_context():
            paid_ticket = Ticket.query.filter_by(ticket_code=self.paid_ticket_code).first()
            main_ev = paid_ticket.booking.event
            main_ev.status = "finished"
            db.session.commit()

        self.assertEqual(
            self.client.post("/api/scan/validate", json={"code": self.paid_qr_token}, headers=headers).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/api/scan/check-in", json={"code": self.paid_ticket_code}, headers=headers).status_code,
            400,
        )

        with self.app.app_context():
            paid_ticket = Ticket.query.filter_by(ticket_code=self.paid_ticket_code).first()
            main_ev = paid_ticket.booking.event
            main_ev.status = "archived"
            db.session.commit()

        self.assertEqual(
            self.client.post("/api/scan/check-in", json={"code": self.paid_qr_token}, headers=headers).status_code,
            400,
        )

        # Verify rejected attempts caused zero DB mutations or stats inflation
        stats = self.client.get("/api/scan/stats", headers=headers).get_json()["data"]
        self.assertEqual(stats["success_count"], 0)
        with self.app.app_context():
            t_ended_db = Ticket.query.filter_by(ticket_code="TKT-ENDED-01").first()
            t_paid_db = Ticket.query.filter_by(ticket_code=self.paid_ticket_code).first()
            self.assertEqual(t_ended_db.status, "valid")
            self.assertIsNone(t_ended_db.checked_in_at)
            self.assertEqual(t_paid_db.status, "valid")
            self.assertIsNone(t_paid_db.checked_in_at)
