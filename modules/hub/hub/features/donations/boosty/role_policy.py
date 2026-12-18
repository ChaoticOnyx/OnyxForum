"""Pure role policy shared by forms and synchronization."""
import datetime
import json


def donator_rules(settings):
    raw = settings.get("boosty_donator_roles")
    if raw:
        try:
            rules = json.loads(raw)
        except (TypeError, ValueError):
            rules = []
        return [
            {
                "guild_id": str(item.get("guild_id") or ""),
                "role_id": str(item.get("role_id") or ""),
                "mode": item.get("mode") if item.get("mode") in ("Permanent", "BalanceBased") else "Permanent",
                "enabled": bool(item.get("enabled", True)),
            }
            for item in rules
            if isinstance(item, dict) and item.get("guild_id") and item.get("role_id")
        ]
    guild_id = str(settings.get("boosty_discord_guild_id") or "")
    role_id = str(settings.get("boosty_donator_role_id") or "")
    if guild_id and role_id:
        return [{"guild_id": guild_id, "role_id": role_id,
                 "mode": settings.get("boosty_donator_role_mode", "Permanent"), "enabled": True}]
    return []


def has_active_forum_subscription(patron_type_id, patron_until_date, today=None):
    today = today or datetime.datetime.utcnow().date()
    return bool(patron_type_id and patron_until_date and patron_until_date > today)


def should_have_donator_role(mode, credited, balance, active_subscription):
    if mode == "BalanceBased":
        return balance > 0 or active_subscription
    return credited
