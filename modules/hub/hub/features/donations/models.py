"""Database-backed catalogue with stable legacy player IDs."""
from sqlalchemy import Column, ForeignKey, Integer, String, Text, Boolean, text
from flaskbb.extensions import db_hub
from flaskbb.utils.database import UTCDateTime
from flaskbb.utils.helpers import time_utcnow


class DonationTier(db_hub.Model):
    __bind_key__ = "hub"
    __tablename__ = "donation_tiers"
    id = Column(Integer, ForeignKey("patron_types.id", ondelete="RESTRICT"), primary_key=True, autoincrement=False)
    type = Column(String(32), nullable=False, index=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=False, default="")
    image = Column(String(2048), nullable=False, default="")
    price_opyxes = Column(Integer, nullable=False)
    discord_role = Column(String(50), nullable=False, default="")
    position = Column(Integer, nullable=False, default=0)
    enabled = Column(Boolean, nullable=False, default=True, server_default=text("1"))
    deleted_at = Column(UTCDateTime(timezone=True), nullable=True, index=True)
    created_at = Column(UTCDateTime(timezone=True), nullable=False, default=time_utcnow)
    updated_at = Column(UTCDateTime(timezone=True), nullable=False, default=time_utcnow, onupdate=time_utcnow)

    def as_dict(self):
        return {key: getattr(self, key) for key in (
            "id", "type", "title", "description", "image", "price_opyxes",
            "discord_role", "position", "enabled")}
