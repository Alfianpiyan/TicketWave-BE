from datetime import datetime, timedelta, timezone
from app.config.extensions import db

WIB_TZ = timezone(timedelta(hours=7))


def is_event_ended(event, now_wib=None):
    """
    Cek apakah acara sudah selesai dan tiket tidak boleh dipakai check-in lagi.
    Aturan resmi:
    1. Status 'finished' atau 'archived' -> selesai.
    2. Event 'single' dengan event_date:
       - Jika event_end_time tersedia, selesai bila waktu WIB saat ini > combine(event_date, event_end_time).
       - Jika event_end_time tidak diisi, selesai hanya bila tanggal WIB saat ini > event_date.
    3. Event 'festival' tanpa jadwal selesai mengikuti status 'finished' / 'archived'.
    """
    if event is None:
        return False, None

    if event.status in ("finished", "archived"):
        return True, f"Acara telah berstatus {event.status}."

    if now_wib is None:
        now_wib = datetime.now(timezone.utc).astimezone(WIB_TZ)
    elif now_wib.tzinfo is None:
        now_wib = now_wib.replace(tzinfo=WIB_TZ)
    else:
        now_wib = now_wib.astimezone(WIB_TZ)

    if event.event_type == "single" and event.event_date:
        if event.event_end_time:
            end_dt = datetime.combine(event.event_date, event.event_end_time, tzinfo=WIB_TZ)
            if now_wib > end_dt:
                return True, f"Waktu selesai acara ({event.event_date.isoformat()} {event.event_end_time.strftime('%H:%M')} WIB) telah berlalu."
        elif now_wib.date() > event.event_date:
            return True, f"Tanggal pelaksanaan acara ({event.event_date.isoformat()}) telah berakhir."

    return False, None


class Event(db.Model):
    """
    event_type: single | festival
    - single  -> pakai field artist_name, event_date, event_time, event_end_time (opsional)
    - festival -> pakai days_count, detail artis per hari ada di FestivalArtist

    status mengikuti alur:
    draft -> published -> on_sale -> sales_closed -> ongoing -> finished -> archived

    poster_url & banner_url disimpan sebagai URL Cloudinary.
    """
    __tablename__ = "events"

    id = db.Column(db.Integer, primary_key=True)
    agency_id = db.Column(db.Integer, db.ForeignKey("agencies.id"), nullable=False)

    event_type = db.Column(db.String(20), nullable=False)  # single | festival
    name = db.Column(db.String(200), nullable=False)
    artist_name = db.Column(db.String(200), nullable=True)  # dipakai kalau event_type=single

    poster_url = db.Column(db.String(500), nullable=True)
    banner_url = db.Column(db.String(500), nullable=True)

    venue = db.Column(db.String(200), nullable=False)
    city = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text, nullable=True)

    event_date = db.Column(db.Date, nullable=True)   # dipakai kalau single
    event_time = db.Column(db.Time, nullable=True)    # jam mulai kalau single
    event_end_time = db.Column(db.Time, nullable=True)  # jam selesai resmi kalau single
    days_count = db.Column(db.Integer, nullable=True)  # dipakai kalau festival

    status = db.Column(db.String(20), nullable=False, default="draft")

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    agency = db.relationship("Agency", back_populates="events")
    festival_artists = db.relationship("FestivalArtist", back_populates="event", cascade="all, delete-orphan")
    ticket_types = db.relationship("TicketType", back_populates="event", cascade="all, delete-orphan")

    def to_dict(self, include_artists=False):
        data = {
            "id": self.id,
            "agency_id": self.agency_id,
            "event_type": self.event_type,
            "name": self.name,
            "artist_name": self.artist_name,
            "poster_url": self.poster_url,
            "banner_url": self.banner_url,
            "venue": self.venue,
            "city": self.city,
            "description": self.description,
            "event_date": self.event_date.isoformat() if self.event_date else None,
            "event_time": self.event_time.isoformat() if self.event_time else None,
            "event_end_time": self.event_end_time.isoformat() if self.event_end_time else None,
            "days_count": self.days_count,
            "status": self.status,
            "is_event_ended": is_event_ended(self)[0],
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
        if include_artists:
            data["festival_artists"] = [fa.to_dict() for fa in self.festival_artists]
        return data
