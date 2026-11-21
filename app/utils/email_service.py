"""
Helper pengiriman email transaksional TicketWave berbasis SMTP stdlib.
Jika SMTP belum dikonfigurasi pada .env, jatuh aman ke mode log tanpa membocorkan kredensial.
"""

from email.message import EmailMessage
import smtplib
import ssl

from flask import current_app, has_app_context


def _smtp_settings():
    cfg = current_app.config if has_app_context() else {}
    return {
        "host": str(cfg.get("SMTP_HOST") or "").strip(),
        "port": int(cfg.get("SMTP_PORT") or 587),
        "email": str(cfg.get("SMTP_EMAIL") or "").strip(),
        "password": str(cfg.get("SMTP_PASSWORD") or "").strip(),
        "use_tls": bool(cfg.get("SMTP_USE_TLS", True)),
        "from_name": str(cfg.get("SMTP_FROM_NAME") or "TicketWave").strip(),
    }


def is_smtp_configured() -> bool:
    settings = _smtp_settings()
    return bool(
        settings["host"]
        and settings["port"] > 0
        and settings["email"]
        and settings["password"]
    )


def send_email(to: str, subject: str, html_body: str, text_body: str = None) -> dict:
    """
    Kirim email via SMTP bila terkonfigurasi.
    Return dict status terstruktur tanpa pernah mengekspos SMTP_PASSWORD.
    """
    settings = _smtp_settings()
    if not is_smtp_configured():
        return {
            "sent": False,
            "mode": "log_only",
            "reason": "SMTP belum terkonfigurasi (SMTP_HOST/SMTP_EMAIL/SMTP_PASSWORD kosong).",
        }

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{settings['from_name']} <{settings['email']}>"
    msg["To"] = to
    msg.set_content(text_body or "Silakan buka email ini dalam tampilan HTML.")
    msg.add_alternative(html_body, subtype="html")

    try:
        context = ssl.create_default_context()
        if settings["port"] == 465 and not settings["use_tls"]:
            with smtplib.SMTP_SSL(settings["host"], settings["port"], timeout=10, context=context) as server:
                server.login(settings["email"], settings["password"])
                server.send_message(msg)
        else:
            with smtplib.SMTP(settings["host"], settings["port"], timeout=10) as server:
                if settings["use_tls"]:
                    server.starttls(context=context)
                server.login(settings["email"], settings["password"])
                server.send_message(msg)
        return {"sent": True, "mode": "smtp", "reason": None}
    except Exception:
        return {
            "sent": False,
            "mode": "smtp_error",
            "reason": "Gagal mengirim email melalui server SMTP.",
        }


def send_verification_email(to_email: str, user_name: str, verification_link: str) -> dict:
    subject = "Verifikasi Email Akun TicketWave"
    html_body = (
        f"<h2>Halo {user_name},</h2>"
        "<p>Terima kasih telah mendaftar di TicketWave. Silakan verifikasi email Anda melalui tautan berikut:</p>"
        f"<p><a href=\"{verification_link}\">Verifikasi Email Sekarang</a></p>"
        "<p>Tautan berlaku selama 24 jam.</p>"
    )
    text_body = f"Halo {user_name},\nVerifikasi email Anda melalui: {verification_link}\nBerlaku 24 jam."
    result = send_email(to_email, subject, html_body, text_body)
    if not result["sent"]:
        print(f"[EMAIL VERIFICATION - {result['mode']}] To: {to_email} | Link: {verification_link}")
    return result


def send_password_reset_email(to_email: str, user_name: str, reset_link: str, reset_token: str) -> dict:
    subject = "Reset Kata Sandi TicketWave"
    html_body = (
        f"<h2>Halo {user_name},</h2>"
        "<p>Kami menerima permintaan pengaturan ulang kata sandi akun TicketWave Anda.</p>"
        f"<p><a href=\"{reset_link}\">Atur Ulang Kata Sandi</a></p>"
        f"<p>Token reset: <code>{reset_token}</code> (berlaku 1 jam).</p>"
        "<p>Abaikan email ini jika Anda tidak merasa meminta reset kata sandi.</p>"
    )
    text_body = (
        f"Halo {user_name},\nTautan reset kata sandi: {reset_link}\n"
        f"Token reset: {reset_token} (berlaku 1 jam)."
    )
    result = send_email(to_email, subject, html_body, text_body)
    if not result["sent"]:
        print(f"[PASSWORD RESET - {result['mode']}] To: {to_email} | Link: {reset_link}")
    return result
