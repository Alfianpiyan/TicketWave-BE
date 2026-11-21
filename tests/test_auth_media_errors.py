from datetime import date, time
import io
import unittest
from unittest.mock import patch

import cloudinary
import cloudinary.exceptions
from flask_jwt_extended import create_access_token

from app import create_app
from app.config.extensions import db
from app.models.agency import Agency
from app.models.event import Event
from app.models.user import User
from app.utils.email_service import (
    is_smtp_configured,
    send_password_reset_email,
    send_verification_email,
)
from app.utils.upload_service import extract_cloudinary_public_id, is_cloudinary_configured


class AuthMediaAndErrorTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app("testing")
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

        with self.app.app_context():
            db.create_all()
            admin = User(
                name="Admin One",
                email="admin.unit@test.local",
                phone="081200010001",
                role="admin",
                email_verified=True,
            )
            admin.set_password("StrongPass123!")

            user = User(
                name="User One",
                email="user.unit@test.local",
                phone="081200010002",
                role="user",
                email_verified=True,
            )
            user.set_password("StrongPass123!")

            other = User(
                name="User Two",
                email="user.two@test.local",
                phone="081200010003",
                role="user",
                email_verified=True,
            )
            other.set_password("StrongPass123!")

            db.session.add_all([admin, user, other])
            db.session.commit()
            self.admin_id = admin.id
            self.user_id = user.id

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def test_update_profile_and_logout_token_revocation(self):
        login_resp = self.client.post(
            "/api/auth/login",
            json={"email": "user.unit@test.local", "password": "StrongPass123!"},
        )
        self.assertEqual(login_resp.status_code, 200)
        tokens = login_resp.get_json()["data"]
        access = tokens["access_token"]
        refresh = tokens["refresh_token"]
        headers = {"Authorization": f"Bearer {access}"}

        # Update profile succeeds
        upd = self.client.put(
            "/api/auth/me",
            json={"name": "User Renamed", "phone": "081299887766"},
            headers=headers,
        )
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.get_json()["data"]["name"], "User Renamed")
        self.assertEqual(upd.get_json()["data"]["phone"], "081299887766")

        # Duplicate phone returns 409
        dup = self.client.put(
            "/api/auth/me",
            json={"phone": "081200010003"},
            headers=headers,
        )
        self.assertEqual(dup.status_code, 409)

        # Logout revokes both access and refresh tokens server-side
        out = self.client.post(
            "/api/auth/logout",
            json={"refresh_token": refresh},
            headers=headers,
        )
        self.assertEqual(out.status_code, 200)

        self.assertEqual(self.client.get("/api/auth/me", headers=headers).status_code, 401)
        self.assertEqual(
            self.client.put("/api/auth/me", json={"name": "Again"}, headers=headers).status_code,
            401,
        )
        self.assertEqual(
            self.client.get("/api/checkout/my-bookings", headers=headers).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/refresh",
                headers={"Authorization": f"Bearer {refresh}"},
            ).status_code,
            401,
        )

    def test_email_service_log_fallback_and_password_reset_response(self):
        with self.app.app_context():
            self.assertFalse(is_smtp_configured())
            res_ver = send_verification_email("user.unit@test.local", "User One", "http://localhost/verify")
            res_rst = send_password_reset_email("user.unit@test.local", "User One", "http://localhost/reset", "tok123")
            self.assertFalse(res_ver["sent"])
            self.assertEqual(res_ver["mode"], "log_only")
            self.assertFalse(res_rst["sent"])
            self.assertEqual(res_rst["mode"], "log_only")

        resp = self.client.post(
            "/api/auth/request-password-reset",
            json={"email": "user.unit@test.local"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["data"]["email_delivery"], "log_only")

    def test_error_status_codes_and_cloudinary_gateway_and_public_id_extraction(self):
        with self.app.app_context():
            admin_token = create_access_token(identity=str(self.admin_id))
            user_token = create_access_token(identity=str(self.user_id))
            agency = Agency(name="Agensi Error", pic_name="PIC", email="ag@test.local", phone="0812111")
            db.session.add(agency)
            db.session.flush()
            event = Event(
                agency_id=agency.id,
                event_type="single",
                name="Draft Secret Event",
                artist_name="Artist",
                venue="Venue",
                city="Bandung",
                event_date=date(2026, 12, 25),
                event_time=time(19, 0),
                status="draft",
            )
            db.session.add(event)
            db.session.commit()
            agency_id = agency.id
            event_id = event.id

        # Non-admin denied with true 403; draft event returns 403 publicly; missing event returns true 404
        self.assertEqual(
            self.client.get("/api/agencies", headers={"Authorization": f"Bearer {user_token}"}).status_code,
            403,
        )
        self.assertEqual(self.client.get(f"/api/public/events/{event_id}").status_code, 403)
        self.assertEqual(self.client.get("/api/public/events/999999").status_code, 404)

        # Public ID extractor handles versioned & unversioned URLs safely
        self.assertEqual(
            extract_cloudinary_public_id(
                "https://res.cloudinary.com/demo/image/upload/v1700000/ticketwave/events/sample_abc.jpg"
            ),
            "ticketwave/events/sample_abc",
        )
        self.assertIsNone(extract_cloudinary_public_id("https://example.com/not-cloudinary.png"))

        # Missing Cloudinary config triggers 503 UploadGatewayError instead of raw 500
        with self.app.app_context():
            self.app.config["CLOUDINARY_CLOUD_NAME"] = ""
            self.app.config["CLOUDINARY_API_KEY"] = ""
            self.app.config["CLOUDINARY_API_SECRET"] = ""
            cloudinary.config(cloud_name="", api_key="", api_secret="")
            self.assertFalse(is_cloudinary_configured())

        resp_503 = self.client.post(
            f"/api/agencies/{agency_id}/logo",
            data={"logo": (io.BytesIO(b"fake-png-bytes"), "logo.png")},
            content_type="multipart/form-data",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(resp_503.status_code, 503)

        # Valid Cloudinary config: mock upload & replacement delete_image
        with self.app.app_context():
            self.app.config["CLOUDINARY_CLOUD_NAME"] = "demo-cloud"
            self.app.config["CLOUDINARY_API_KEY"] = "123456"
            self.app.config["CLOUDINARY_API_SECRET"] = "secret-xyz"
            cloudinary.config(cloud_name="demo-cloud", api_key="123456", api_secret="secret-xyz")
            self.assertTrue(is_cloudinary_configured())

        with patch("app.utils.upload_service.cloudinary.uploader.upload") as mock_upload, patch(
            "app.utils.upload_service.cloudinary.uploader.destroy"
        ) as mock_destroy:
            mock_upload.side_effect = [
                {"secure_url": "https://res.cloudinary.com/demo-cloud/image/upload/v1/ticketwave/agencies/first.png"},
                {"secure_url": "https://res.cloudinary.com/demo-cloud/image/upload/v2/ticketwave/agencies/second.png"},
            ]
            r1 = self.client.post(
                f"/api/agencies/{agency_id}/logo",
                data={"logo": (io.BytesIO(b"img1"), "a.png")},
                content_type="multipart/form-data",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            r2 = self.client.post(
                f"/api/agencies/{agency_id}/logo",
                data={"logo": (io.BytesIO(b"img2"), "b.png")},
                content_type="multipart/form-data",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            mock_destroy.assert_called_once()
            self.assertEqual(mock_destroy.call_args.args[0], "ticketwave/agencies/first")

        # Cloudinary gateway error maps to 503 on event poster upload
        with patch(
            "app.utils.upload_service.cloudinary.uploader.upload",
            side_effect=cloudinary.exceptions.AuthorizationRequired("Invalid credentials"),
        ):
            r_fail = self.client.post(
                f"/api/events/{event_id}/poster",
                data={"poster": (io.BytesIO(b"img3"), "poster.png")},
                content_type="multipart/form-data",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            self.assertEqual(r_fail.status_code, 503)


if __name__ == "__main__":
    unittest.main()
