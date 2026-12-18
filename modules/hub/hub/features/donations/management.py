"""Validation and transactional edits for the subscription/Discord editors."""
import re
import json
import hashlib
from urllib.parse import urlsplit
from flaskbb.extensions import db_hub
from flaskbb.utils.helpers import time_utcnow
from hub.models import PatronType
from .models import DonationTier
from .boosty.models import BoostyDiscordRoleMapping, BoostyDonatorRoleRule, BoostyDiscordGuild, BoostyDiscordAction


def _text(value, label, maximum, required=False):
    value = str(value or "").strip()
    if len(value) > maximum or (required and not value):
        raise ValueError("{}: заполните поле (не более {} символов)".format(label, maximum))
    return value


def _snowflake(value, label, required=True):
    value = _text(value, label, 64, required)
    if value and not value.isdigit():
        raise ValueError("{}: ID должен состоять из цифр".format(label))
    return value


def _id(value):
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not str(value).isdigit() or int(value) <= 0:
        raise ValueError("Некорректный идентификатор строки")
    return int(value)


def validate_tiers(payload, known_ids):
    if not isinstance(payload, list) or len(payload) > 200:
        raise ValueError("Ожидается список уровней (не более 200)")
    result, seen_ids, types = [], set(), set()
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("Некорректная строка уровня")
        tier_id = _id(item.get("id"))
        if tier_id and (tier_id not in known_ids or tier_id in seen_ids):
            raise ValueError("Уровень не найден или передан дважды")
        seen_ids.add(tier_id) if tier_id else None
        tier_type = _text(item.get("type"), "Код уровня", 32, True)
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", tier_type):
            raise ValueError("Код уровня: латинские строчные буквы, цифры, _ и -")
        title = _text(item.get("title"), "Название", 255, True)
        price = str(item.get("price_opyxes", ""))
        if not price.isdigit() or not 1 <= int(price) <= 2147483647:
            raise ValueError("Стоимость: целое положительное количество опиксов")
        image = _text(item.get("image"), "Изображение", 2048)
        if image and (urlsplit(image).scheme not in ("http", "https") or not urlsplit(image).netloc):
            raise ValueError("Изображение: укажите полный HTTP(S) URL")
        if tier_type in types:
            raise ValueError("Код уровня используется дважды")
        types.add(tier_type)
        result.append(dict(id=tier_id, type=tier_type, title=title, price_opyxes=int(price), image=image,
            description=_text(item.get("description"), "Описание", 20000),
            discord_role=_snowflake(item.get("discord_role"), "Роль уровня", False),
            enabled=bool(item.get("enabled", True))))
    return result


def editor_revision(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def tier_payload():
    return [tier.as_dict() for tier in DonationTier.query.filter_by(deleted_at=None)
        .order_by(DonationTier.position.asc(), DonationTier.id.asc()).all()]


def discord_payload():
    groups = {guild.guild_id: {"guild_id": guild.guild_id, "donator_rules": [], "mappings": []}
        for guild in BoostyDiscordGuild.query.all()}
    for rule in BoostyDonatorRoleRule.query.order_by(BoostyDonatorRoleRule.id.asc()).all():
        groups.setdefault(rule.guild_id, {"guild_id": rule.guild_id, "donator_rules": [], "mappings": []})["donator_rules"].append(rule.as_dict())
    for mapping in BoostyDiscordRoleMapping.query.order_by(BoostyDiscordRoleMapping.id.asc()).all():
        groups.setdefault(mapping.guild_id, {"guild_id": mapping.guild_id, "donator_rules": [], "mappings": []})["mappings"].append({
            "id": mapping.id, "role_id": mapping.role_id, "enabled": mapping.enabled,
            "tier_id": str(mapping.donation_tier_id) if mapping.donation_tier_id else "legacy:" + mapping.tier_id})
    return [groups[key] for key in sorted(groups)]


def _check_revision(expected, payload):
    if expected is not None and expected != editor_revision(payload):
        raise ValueError("Страница уже изменена в другой вкладке. Обновите её перед сохранением.")


def save_tiers(payload, expected_revision=None):
    records = {tier.id: tier for tier in DonationTier.query.filter_by(deleted_at=None).with_for_update().all()}
    _check_revision(expected_revision, tier_payload())
    rows = validate_tiers(payload, set(records))
    retained = {row["id"] for row in rows if row["id"]}
    deleted_ids = set(records) - retained
    now = time_utcnow()
    for tier_id in deleted_ids:
        records[tier_id].deleted_at = now
        records[tier_id].enabled = False
        BoostyDiscordRoleMapping.query.filter_by(donation_tier_id=tier_id).update({"enabled": False}, synchronize_session=False)
    db_hub.session.flush()
    for position, values in enumerate(rows):
        values = dict(values)
        tier_id = values.pop("id")
        if tier_id:
            tier = records[tier_id]
            legacy = PatronType.query.get(tier_id)
        else:
            legacy = PatronType(type=values["type"], cost_dollars=0, discord_role=values["discord_role"])
            db_hub.session.add(legacy)
            db_hub.session.flush()
            tier = DonationTier(id=legacy.id)
            db_hub.session.add(tier)
        for key, value in values.items():
            setattr(tier, key, value)
        tier.position = position
        legacy.type, legacy.discord_role = tier.type, tier.discord_role
        BoostyDiscordRoleMapping.query.filter_by(donation_tier_id=tier.id).update({"tier_name": tier.title}, synchronize_session=False)
    db_hub.session.commit()
    return {"saved": len(rows), "deleted": len(deleted_ids)}


def validate_discord(payload, tiers, existing_mappings):
    if not isinstance(payload, list) or len(payload) > 100:
        raise ValueError("Ожидается список серверов (не более 100)")
    donors, mappings, seen_guilds, seen_mapping_ids, used_roles, used_tiers = [], [], set(), set(), set(), set()
    for group in payload:
        guild_id = _snowflake(group.get("guild_id"), "Сервер Discord")
        if guild_id in seen_guilds:
            raise ValueError("Сервер Discord указан дважды")
        seen_guilds.add(guild_id)
        for rule in group.get("donator_rules", []):
            role_id = _snowflake(rule.get("role_id"), "Роль донатера")
            mode = rule.get("mode")
            if mode not in ("Permanent", "BalanceBased"):
                raise ValueError("Некорректный режим роли донатера")
            if (guild_id, role_id) in used_roles:
                raise ValueError("Роль используется в сервере дважды")
            used_roles.add((guild_id, role_id))
            donors.append(dict(guild_id=guild_id, role_id=role_id, mode=mode, enabled=bool(rule.get("enabled"))))
        for rule in group.get("mappings", []):
            mapping_id = _id(rule.get("id"))
            if mapping_id and (mapping_id not in existing_mappings or mapping_id in seen_mapping_ids):
                raise ValueError("Соответствие не найдено или передано дважды")
            seen_mapping_ids.add(mapping_id) if mapping_id else None
            selection = str(rule.get("tier_id") or "")
            if selection.startswith("legacy:"):
                old = existing_mappings.get(mapping_id)
                if old is None or old.donation_tier_id or selection != "legacy:" + old.tier_id:
                    raise ValueError("Выберите уровень из Boosty Tier")
                donation_tier_id, external_id, title = None, old.tier_id, old.tier_name
            else:
                donation_tier_id = _id(selection)
                tier = tiers.get(donation_tier_id)
                if tier is None:
                    raise ValueError("Уровень не найден в Boosty Tier")
                external_id = "forum:{}".format(tier.id)
                title = tier.title
            role_id = _snowflake(rule.get("role_id"), "Роль уровня")
            if (guild_id, role_id) in used_roles or (guild_id, external_id) in used_tiers:
                raise ValueError("Роль или уровень указан в сервере дважды")
            used_roles.add((guild_id, role_id)); used_tiers.add((guild_id, external_id))
            mappings.append(dict(id=mapping_id, guild_id=guild_id, role_id=role_id, tier_id=external_id,
                donation_tier_id=donation_tier_id, tier_name=title,
                enabled=bool(rule.get("enabled"))))
    return donors, mappings


def save_discord(payload, expected_revision=None):
    existing = {row.id: row for row in BoostyDiscordRoleMapping.query.with_for_update().all()}
    tiers = {tier.id: tier for tier in DonationTier.query.filter_by(deleted_at=None).all()}
    _check_revision(expected_revision, discord_payload())
    donors, mappings = validate_discord(payload, tiers, existing)
    old_donors = {(row.guild_id, row.role_id): row for row in BoostyDonatorRoleRule.query.with_for_update().all()}
    old_roles = {(row.guild_id, row.role_id) for row in existing.values()} | set(old_donors)
    new_roles = {(row["guild_id"], row["role_id"]) for row in donors + mappings if row["enabled"]}
    retained = {row["id"] for row in mappings if row["id"]}
    by_id = {row["id"]: row for row in mappings if row["id"]}
    for mapping_id, record in existing.items():
        if mapping_id not in retained:
            db_hub.session.delete(record)
        elif (record.guild_id, record.tier_id) != (by_id[mapping_id]["guild_id"], by_id[mapping_id]["tier_id"]):
            record.tier_id = "editing:{}".format(mapping_id)
    donor_keys = {(row["guild_id"], row["role_id"]) for row in donors}
    for key, record in old_donors.items():
        if key not in donor_keys:
            db_hub.session.delete(record)
    old_guilds = {row.guild_id: row for row in BoostyDiscordGuild.query.all()}
    new_guilds = {str(group["guild_id"]) for group in payload}
    for guild_id in set(old_guilds) - new_guilds:
        db_hub.session.delete(old_guilds[guild_id])
    for guild_id in new_guilds - set(old_guilds):
        db_hub.session.add(BoostyDiscordGuild(guild_id=guild_id))
    db_hub.session.flush()
    for values in donors:
        key = (values["guild_id"], values["role_id"])
        record = old_donors.get(key)
        if record is None:
            record = BoostyDonatorRoleRule()
            db_hub.session.add(record)
        for field, value in values.items():
            setattr(record, field, value)
    for values in mappings:
        values = dict(values)
        mapping_id = values.pop("id")
        record = existing.get(mapping_id)
        if record is None:
            record = BoostyDiscordRoleMapping()
            db_hub.session.add(record)
        for field, value in values.items():
            setattr(record, field, value)
    for guild_id, role_id in old_roles - new_roles:
        queue_recorded_role_removal(guild_id, role_id)
    db_hub.session.commit()
    return old_roles - new_roles


def queue_recorded_role_removal(guild_id, role_id):
    seen = set()
    audits = (BoostyDiscordAction.query
        .filter_by(guild_id=guild_id, role_id=role_id, status="Processed")
        .filter(BoostyDiscordAction.action.in_(("Assign", "Remove")))
        .order_by(BoostyDiscordAction.id.desc()).all())
    for audit in audits:
        key = ("discord", audit.discord_user_id) if audit.discord_user_id else ("account", audit.account_id)
        if key in seen:
            continue
        seen.add(key)
        if audit.action == "Assign":
            pending = BoostyDiscordAction.query.filter_by(
                account_id=audit.account_id, discord_user_id=audit.discord_user_id,
                guild_id=guild_id, role_id=role_id, action="RemoveRole", status="Pending").first()
            if pending is None:
                db_hub.session.add(BoostyDiscordAction(
                    account_id=audit.account_id, player_id=audit.player_id,
                    guild_id=guild_id, discord_user_id=audit.discord_user_id,
                    role_id=role_id, action="RemoveRole", status="Pending"))


def delete_discord_rule(kind, rule_id, expected_revision):
    model = BoostyDonatorRoleRule if kind == "donator" else BoostyDiscordRoleMapping
    record = model.query.filter_by(id=rule_id).with_for_update().first()
    if record is None:
        raise ValueError("Правило уже удалено. Обновите страницу.")
    _check_revision(expected_revision, discord_payload())
    guild_id, role_id = record.guild_id, record.role_id
    db_hub.session.delete(record)
    db_hub.session.flush()
    still_managed = (
        BoostyDonatorRoleRule.query.filter_by(guild_id=guild_id, role_id=role_id, enabled=True).first()
        or BoostyDiscordRoleMapping.query.filter_by(guild_id=guild_id, role_id=role_id, enabled=True).first())
    if not still_managed:
        queue_recorded_role_removal(guild_id, role_id)
    db_hub.session.commit()
    return editor_revision(discord_payload())
