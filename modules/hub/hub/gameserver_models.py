# coding: utf-8
import attr
import datetime
from ipaddress import IPv4Address
import pytz
from threading import Lock

from flaskbb.extensions import db
from sqlalchemy import Column, DateTime, Integer, MetaData, String, Text, false, literal
from sqlalchemy.dialects.mysql import INTEGER, MEDIUMTEXT, SMALLINT, TINYINT, VARCHAR
from sqlalchemy.orm import column_property
from sqlalchemy.ext.declarative import declared_attr


# =================================================
# DTOs (НЕ МЕНЯЕМ)
# =================================================

@attr.s
class BanRecord:
    ckey = attr.ib()
    bantime = attr.ib()
    expiration_time = attr.ib()
    a_ckey = attr.ib()
    bantype = attr.ib()
    expired = attr.ib()
    role = attr.ib()
    unbanned = attr.ib()
    unbanned_ckey = attr.ib()
    unbanned_datetime = attr.ib()
    reason = attr.ib()
    desc = attr.ib(default="")


@attr.s
class ConnectionRecord:
    datetime = attr.ib()
    ckey = attr.ib()
    ip = attr.ib()
    computerid = attr.ib()


@attr.s
class AdminRecord:
    ckey = attr.ib()
    rank = attr.ib()
    flags = attr.ib()


# =================================================
# Base (erro_*) models (НЕ МЕНЯЕМ)
# =================================================

class ErroBan:
    id = Column(Integer, primary_key=True, nullable=False)
    bantime = Column(DateTime, nullable=False)
    serverip = Column(String(32), nullable=False)
    bantype = Column(String(32), nullable=False)
    reason = Column(Text, nullable=False)
    job = Column(String(32))
    duration = Column(Integer, nullable=False)
    rounds = Column(Integer)
    expiration_time = Column(DateTime, nullable=False)
    ckey = Column(String(32), nullable=False)
    computerid = Column(String(32), nullable=False)
    ip = Column(String(32), nullable=False)
    a_ckey = Column(String(32), nullable=False)
    a_computerid = Column(String(32), nullable=False)
    a_ip = Column(String(32), nullable=False)
    who = Column(Text, nullable=False)
    adminwho = Column(Text, nullable=False)
    edits = Column(Text)
    unbanned = Column(TINYINT(1))
    unbanned_datetime = Column(DateTime)
    unbanned_reason = Column(Text)
    unbanned_ckey = Column(String(32))
    unbanned_computerid = Column(String(32))
    unbanned_ip = Column(String(32))
    server_id = Column(String(32), primary_key=True, nullable=False)

    def get_ban_record(self):
        # Важно: astimezone() на naive datetime падает.
        # Предполагаем, что значения уже tz-aware (как было в исходнике).
        bt = self.bantime and self.bantime.astimezone(pytz.UTC)
        et = self.expiration_time and self.expiration_time.astimezone(pytz.UTC)

        bantype_l = (self.bantype or "").lower()

        expired = (
            bantype_l != "permaban"
            and bantype_l != "job_permaban"
            and et is not None
            and et < datetime.datetime.now(datetime.timezone.utc)
        )

        return BanRecord(
            ckey=self.ckey,
            bantime=bt,
            expiration_time=et,
            a_ckey=self.a_ckey,
            bantype=bantype_l,
            expired=expired,
            role=self.job,
            unbanned=self.unbanned,
            unbanned_ckey=self.unbanned_ckey,
            unbanned_datetime=self.unbanned_datetime and self.unbanned_datetime.astimezone(pytz.UTC),
            reason=self.reason,
        )


class Connection:
    id = Column(Integer, primary_key=True)
    datetime = Column(DateTime)
    ckey = Column(VARCHAR(50))
    ip = Column(VARCHAR(50), nullable=False)
    computerid = Column(VARCHAR(50), nullable=False)

    @classmethod
    def filter_ip(cls, value):
        return cls.ip.like(value)

    def get_record(self):
        return ConnectionRecord(
            datetime=self.datetime.astimezone(pytz.UTC),
            ckey=self.ckey,
            ip=self.ip,
            computerid=self.computerid,
        )


class ErroAdmin:
    id = Column(Integer, primary_key=True)
    ckey = Column(VARCHAR(50), nullable=False)
    rank = Column(VARCHAR(50), nullable=False)
    flags = Column(INTEGER, nullable=False)

    def get_record(self):
        return AdminRecord(
            ckey=self.ckey,
            rank=self.rank,
            flags=self.flags,
        )


class ErroWhitelist:
    id = Column(Integer, primary_key=True)
    ckey = Column(String(50), nullable=False, unique=True)
    added_at = Column(DateTime, default=datetime.datetime.utcnow)
    text = Column(Text, nullable=False)


class ErroJobWhitelist:
    id = Column(Integer, primary_key=True)
    ckey = Column(String(50), nullable=False, unique=True)
    job = Column(String(50), nullable=False, unique=True)
    added_at = Column(DateTime, default=datetime.datetime.utcnow)
    text = Column(Text, nullable=False)


# =================================================
# TG adapters for the shared hub records
# =================================================

def _utc(dt: datetime.datetime | None) -> datetime.datetime | None:
    if dt is None:
        return None
    # TG-схема часто хранит naive DATETIME. Считаем их UTC.
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


class _TgAdmin:
    # TG: admin(ckey PK, rank, feedback)
    ckey = Column(VARCHAR(32), primary_key=True, nullable=False)
    rank = Column(VARCHAR(32), nullable=False)
    feedback = Column(VARCHAR(255))

    @declared_attr
    def flags(cls):
        return column_property(literal(0))

    def get_record(self):
        # flags в TG-таблице нет → возвращаем 0 (DTO НЕ МЕНЯЕМ)
        return AdminRecord(ckey=self.ckey, rank=self.rank, flags=0)


class _TgBan:
    # TG: ban (см. describe ban)
    id = Column(Integer, primary_key=True, nullable=False)

    bantime = Column(DateTime, nullable=False)
    server_ip = Column(Integer, nullable=False)
    server_port = Column(SMALLINT, nullable=False)
    round_id = Column(Integer)

    role = Column(VARCHAR(32))
    expiration_time = Column(DateTime)  # может быть NULL
    applies_to_admins = Column(TINYINT(1), nullable=False, default=0)

    reason = Column(VARCHAR(2048), nullable=False)

    ckey = Column(VARCHAR(32))
    ip = Column(Integer)
    computerid = Column(VARCHAR(32))

    a_ckey = Column(VARCHAR(32), nullable=False)
    a_ip = Column(Integer, nullable=False)
    a_computerid = Column(VARCHAR(32), nullable=False)

    who = Column(VARCHAR(2048), nullable=False)
    adminwho = Column(VARCHAR(2048), nullable=False)
    edits = Column(Text)

    unbanned_datetime = Column(DateTime)
    unbanned_ckey = Column(VARCHAR(32))
    unbanned_ip = Column(Integer)
    unbanned_computerid = Column(VARCHAR(32))
    unbanned_round_id = Column(Integer)

    server_ban_role = None
    temporary_ban_types = ("ban", "job_ban")

    def get_ban_record(self):
        bt = _utc(self.bantime)
        et = _utc(self.expiration_time)
        role = None if self.role == self.server_ban_role else self.role
        server_ban, job_ban = ("permaban", "job_permaban") if et is None else self.temporary_ban_types
        expired = (et is not None and et < datetime.datetime.now(datetime.timezone.utc))

        # В TG нет флага unbanned; эквивалент — наличие unbanned_datetime
        unbanned = 1 if self.unbanned_datetime is not None else 0

        return BanRecord(
            ckey=self.ckey,
            bantime=bt and bt.astimezone(pytz.UTC),
            expiration_time=et and et.astimezone(pytz.UTC),
            a_ckey=self.a_ckey,
            bantype=job_ban if role else server_ban,
            expired=expired,
            role=role,
            unbanned=unbanned,
            unbanned_ckey=self.unbanned_ckey,
            unbanned_datetime=_utc(self.unbanned_datetime) and _utc(self.unbanned_datetime).astimezone(pytz.UTC),
            reason=self.reason,
        )


class _TgConnectionLog(Connection):
    # TG: connection_log (см. describe connection_log)
    id = Column(Integer, primary_key=True, nullable=False)
    datetime = Column(DateTime)
    server_ip = Column(Integer, nullable=False)
    server_port = Column(SMALLINT, nullable=False)
    round_id = Column(Integer)
    ckey = Column(VARCHAR(32))
    ip = Column(Integer, nullable=False)
    computerid = Column(VARCHAR(45))

    def _format_ip(self):
        return str(self.ip) if self.ip is not None else None

    def get_record(self):
        dt = _utc(self.datetime)
        return ConnectionRecord(
            datetime=dt and dt.astimezone(pytz.UTC),
            ckey=self.ckey,
            ip=self._format_ip(),
            computerid=self.computerid,
        )


class _RatwoodBan(_TgBan):
    id = Column(INTEGER(unsigned=True), primary_key=True)
    server_ip = Column(INTEGER(unsigned=True), nullable=False)
    server_port = Column(SMALLINT(unsigned=True), nullable=False)
    round_id = Column(INTEGER(unsigned=True), nullable=False)
    applies_to_admins = Column(TINYINT(1, unsigned=True), nullable=False, default=0)
    ip = Column(INTEGER(unsigned=True))
    a_ip = Column(INTEGER(unsigned=True), nullable=False)
    edits = Column(Text().with_variant(MEDIUMTEXT(), "mysql"))
    unbanned_ip = Column(INTEGER(unsigned=True))
    unbanned_round_id = Column(INTEGER(unsigned=True))

    server_ban_role = "Server"
    temporary_ban_types = ("tempban", "job_tempban")


class _RatwoodConnectionLog(_TgConnectionLog):
    server_ip = Column(INTEGER(unsigned=True), nullable=False)
    server_port = Column(SMALLINT(unsigned=True), nullable=False)
    round_id = Column(INTEGER(unsigned=True), nullable=False)
    ckey = Column(VARCHAR(45))
    ip = Column(INTEGER(unsigned=True), nullable=False)

    @classmethod
    def filter_ip(cls, value):
        value = str(value).strip()
        try:
            address = IPv4Address(int(value) if value.isdecimal() else value)
        except ValueError:
            return false()
        return cls.ip == int(address)

    def _format_ip(self):
        return str(IPv4Address(self.ip)) if self.ip is not None else None


class _RatwoodAdminRank:
    rank = Column(VARCHAR(32), primary_key=True)
    flags = Column(SMALLINT(unsigned=True), nullable=False)
    exclude_flags = Column(SMALLINT(unsigned=True), nullable=False)
    can_edit_flags = Column(SMALLINT(unsigned=True), nullable=False)


_SCHEMA_MODELS = {
    "erro": (
        ("ErroBan", ErroBan, "erro_ban"),
        ("Connection", Connection, "connection"),
        ("ErroAdmin", ErroAdmin, "erro_admin"),
    ),
    "tg": (
        ("ErroBan", _TgBan, "ban"),
        ("Connection", _TgConnectionLog, "connection_log"),
        ("ErroAdmin", _TgAdmin, "admin"),
    ),
    "ratwood": (
        ("ErroBan", _RatwoodBan, "ban"),
        ("Connection", _RatwoodConnectionLog, "connection_log"),
        ("ErroAdmin", _TgAdmin, "admin"),
        ("AdminRank", _RatwoodAdminRank, "admin_ranks"),
    ),
}
_WHITELIST_MODELS = (
    ("ErroWhitelist", ErroWhitelist, "erro_whitelist"),
    ("ErroJobWhitelist", ErroJobWhitelist, "erro_job_whitelist"),
)
_game_models = {}
_game_models_lock = Lock()


def get_game_models(server):
    # Each request uses the saved schema, even if a different worker changed it.
    bind_key, schema = server.id, server.database_schema
    cache_key = (bind_key, schema)
    with _game_models_lock:
        if cache_key not in _game_models:
            metadata = MetaData()
            _game_models[cache_key] = {
                key: type(f"{base.__name__}_{bind_key}_{schema}", (db.Model, base), {
                    "__tablename__": table,
                    "__bind_key__": bind_key,
                    "metadata": metadata,
                })
                for key, base, table in _SCHEMA_MODELS[schema] + _WHITELIST_MODELS
            }
        return _game_models[cache_key]


def get_admins_by_rank(server):
    models = get_game_models(server)
    admin = models["ErroAdmin"]
    rank = models.get("AdminRank")
    if rank is None:
        rows = admin.query.with_entities(admin.rank, admin.ckey, admin.flags, literal(0))
    else:
        rows = admin.query.with_entities(admin.rank, admin.ckey, rank.flags, rank.exclude_flags).outerjoin(
            rank, admin.rank == rank.rank,
        )
    rank_to_admins = {}
    for rank_name, ckey, flags, exclude_flags in rows.order_by(admin.rank, admin.ckey):
        admins = rank_to_admins.setdefault(rank_name, [])
        if (flags or 0) & ~(exclude_flags or 0):
            admins.append(ckey)
    return rank_to_admins

