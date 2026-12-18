import asyncio
import logging
import threading
from types import SimpleNamespace

from flask import current_app
from sqlalchemy import func, or_

from flaskbb.extensions import db_hub, discordClient
from flaskbb.utils.helpers import time_utcnow

from hub.models import PointsTransaction, Player

from .constants import DISCORD_FAILED, DISCORD_PENDING, DISCORD_PROCESSED, OPERATION_PROCESSED
from .models import (
    BoostyAccount,
    BoostyAccountLink,
    BoostyDiscordAction,
    BoostyDiscordRoleMapping,
    BoostyOperation,
    BoostyProcessingEvent,
)
from .settings import get_settings
from .donator_rules import donator_rules
from ..catalogue_state import catalogue_ready
from ..models import DonationTier
from .role_policy import has_active_forum_subscription, should_have_donator_role
from .webhooks import queue_event


logger = logging.getLogger("donations.boosty.discord")
_role_tasks = {}
_role_tasks_lock = threading.RLock()


def queue_account_role_sync(account_id, operation_id=None, include_donator=False):
    settings = get_settings()
    if not settings.get("boosty_discord_sync_enabled"):
        return None
    guild_ids = {str(row[0]) for row in BoostyDiscordRoleMapping.query.with_entities(BoostyDiscordRoleMapping.guild_id).distinct().all()}
    guild_ids.update(rule["guild_id"] for rule in donator_rules(settings))
    action_ids = []
    for guild_id in sorted(guild_ids):
        if BoostyDiscordAction.query.filter_by(account_id=account_id, guild_id=guild_id,
                action="Sync", status=DISCORD_PENDING).first():
            continue
        action = BoostyDiscordAction(operation_id=operation_id, account_id=account_id,
            guild_id=guild_id, action="Sync", status=DISCORD_PENDING)
        db_hub.session.add(action)
        db_hub.session.flush()
        action_ids.append(action.id)
    db_hub.session.commit()
    for action_id in action_ids:
        _synchronize_roles(action_id, True)
    return action_ids


def queue_role_removal(account_id, guild_id, role_id, discord_user_id=None):
    """Remove a role that is ceasing to be managed by a deleted mapping."""
    action = BoostyDiscordAction(
        account_id=account_id,
        guild_id=str(guild_id),
        discord_user_id=str(discord_user_id) if discord_user_id else None,
        role_id=str(role_id),
        action="RemoveRole",
        status=DISCORD_PENDING,
    )
    db_hub.session.add(action)
    db_hub.session.commit()
    _synchronize_roles(action.id)
    return action


def process_pending_role_actions(limit=50):
    settings = get_settings()
    if not settings.get("boosty_discord_sync_enabled"):
        return 0
    queue_changed_balance_roles(limit)
    action_ids = [
        item[0] for item in
        BoostyDiscordAction.query.with_entities(BoostyDiscordAction.id)
        .filter(BoostyDiscordAction.status.in_((DISCORD_PENDING, DISCORD_FAILED)))
        .filter(BoostyDiscordAction.attempts < 5)
        .order_by(BoostyDiscordAction.created_at.asc())
        .limit(limit)
        .all()
    ]
    for action_id in action_ids:
        _synchronize_roles(action_id, True)
    return len(action_ids)


def _record_role_action(action, role_id, action_name):
    item = BoostyDiscordAction(
        operation_id=action.operation_id,
        account_id=action.account_id,
        player_id=getattr(action, "player_id", None),
        guild_id=action.guild_id,
        discord_user_id=action.discord_user_id,
        role_id=str(role_id),
        action=action_name,
        status=DISCORD_PROCESSED,
        attempts=1,
        processed_at=time_utcnow(),
    )
    db_hub.session.add(item)
    if action.operation_id:
        db_hub.session.add(BoostyProcessingEvent(
            operation_id=action.operation_id,
            event="DiscordRoleAssigned" if action_name == "Assign" else "DiscordRoleRemoved",
            details={"roleId": str(role_id), "guildId": action.guild_id},
        ))
    event_name = "boosty.discord.role.assigned" if action_name == "Assign" else "boosty.discord.role.removed"
    queue_event(event_name, {
        "accountId": action.account_id,
        "discordUserId": action.discord_user_id,
        "guildId": action.guild_id,
        "roleId": str(role_id),
    }, action.operation_id)
    db_hub.session.commit()


def _synchronize_roles(action_id, include_donator=False):
    """Dispatch Boosty tasks from scheduler threads on the bot's own loop."""
    app = current_app._get_current_object()
    loop = getattr(discordClient, "loop", None)
    is_running = getattr(loop, "is_running", None)
    if not callable(is_running) or not is_running():
        return None
    async def run():
        with app.app_context():
            await _run_role_sync(action_id, include_donator)
    with _role_tasks_lock:
        previous = _role_tasks.get(action_id)
        if previous is not None and not previous.done():
            return previous
        future = asyncio.run_coroutine_threadsafe(run(), loop)
        _role_tasks[action_id] = future
        def finished(completed):
            with _role_tasks_lock:
                if _role_tasks.get(action_id) is completed:
                    _role_tasks.pop(action_id, None)
        future.add_done_callback(finished)
        return future


async def _run_role_sync(action_id, include_donator=False):
    action = BoostyDiscordAction.query.get(action_id)
    if action is None or action.status == DISCORD_PROCESSED:
        return
    action.attempts += 1
    try:
        settings = get_settings()
        if not settings.get("boosty_discord_sync_enabled"):
            db_hub.session.rollback()
            return
        account = BoostyAccount.query.get(action.account_id) if action.account_id else None
        player = account.link.player if account and account.link else None
        if catalogue_ready() and not player and action.player_id:
            player = Player.query.get(action.player_id)
        if account is None and player is None and not action.discord_user_id:
            raise RuntimeError("Discord player does not exist")
        if not action.discord_user_id:
            if player is None or not player.discord_user_id:
                raise RuntimeError("Boosty account is not linked to a Discord player")
            action.discord_user_id = str(player.discord_user_id)
        rules = [item for item in donator_rules(settings) if item["guild_id"] == action.guild_id]
        donor_plan = []
        if rules and player:
            credited = BoostyOperation.query.filter_by(player_id=player.id, status=OPERATION_PROCESSED).filter(
                BoostyOperation.points_transaction_id.isnot(None)).count() > 0
            balance = db_hub.session.query(func.sum(PointsTransaction.change)).filter(
                PointsTransaction.player_id == player.id).scalar() or 0
            active_subscription = has_active_forum_subscription(player.patron_type_id, player.patron_until_date)
            for rule in rules:
                donor_plan.append({"role_id": rule["role_id"], "mode": rule["mode"], "enabled": rule["enabled"],
                    "should_have": bool(rule["enabled"] and should_have_donator_role(
                        rule["mode"], credited, balance, active_subscription))})
        mappings = BoostyDiscordRoleMapping.query.filter_by(guild_id=action.guild_id).all()
        managed_tier_role_ids = {str(mapping.role_id) for mapping in mappings}
        desired_tier_role_ids = set()
        if catalogue_ready():
            if player and has_active_forum_subscription(player.patron_type_id, player.patron_until_date):
                tier = DonationTier.query.get(player.patron_type_id)
                if tier and tier.enabled and tier.deleted_at is None:
                    desired_tier_role_ids = {str(mapping.role_id) for mapping in mappings
                        if mapping.enabled and mapping.donation_tier_id == tier.id}
        elif account and account.is_paid_subscriber and account.tier_id:
            # Preserve existing behaviour until the migration is applied.
            desired_tier_role_ids = {str(mapping.role_id) for mapping in mappings
                if mapping.enabled and str(mapping.tier_id) == str(account.tier_id)}
        # Points helpers can expunge_all() while Discord is awaiting a response.
        # Retain only scalar audit fields across network calls.
        snapshot = {key: getattr(action, key) for key in (
            "id", "operation_id", "account_id", "guild_id", "discord_user_id", "role_id", "action")}
        snapshot["player_id"] = player.id if player and catalogue_ready() else None
        db_hub.session.commit()
        action = SimpleNamespace(**snapshot)
        guild = await discordClient.fetch_guild(int(action.guild_id))
        try:
            member = await guild.fetch_member(int(action.discord_user_id))
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                action = BoostyDiscordAction.query.get(action_id)
                action.status = DISCORD_PROCESSED
                action.processed_at = time_utcnow()
                action.last_error = None
                db_hub.session.commit()
                return
            raise
        roles = await guild.fetch_roles()
        roles_by_id = {str(role.id): role for role in roles}
        current_role_ids = {str(role.id) for role in member.roles}

        if action.action == "RemoveRole":
            role = roles_by_id.get(str(action.role_id))
            if role and str(action.role_id) in current_role_ids:
                await member.remove_roles(role)
                queue_event("boosty.discord.role.removed", {
                    "accountId": action.account_id,
                    "discordUserId": action.discord_user_id,
                    "guildId": action.guild_id,
                    "roleId": str(action.role_id),
                })
            _record_role_action(action, str(action.role_id), "Remove")
            action = BoostyDiscordAction.query.get(action_id)
            action.status = DISCORD_PROCESSED
            action.processed_at = time_utcnow()
            action.last_error = None
            db_hub.session.commit()
            return

        remove_ids = (current_role_ids & managed_tier_role_ids) - desired_tier_role_ids
        add_ids = desired_tier_role_ids - current_role_ids
        for role_id in remove_ids:
            role = roles_by_id.get(role_id)
            if role:
                await member.remove_roles(role)
                _record_role_action(action, role_id, "Remove")
        for role_id in add_ids:
            role = roles_by_id.get(role_id)
            if role is None:
                raise RuntimeError("Configured Discord role {} was not found".format(role_id))
            await member.add_roles(role)
            _record_role_action(action, role_id, "Assign")

        for rule in donor_plan:
            role_id = rule["role_id"]
            role = roles_by_id.get(role_id)
            if role is None:
                raise RuntimeError("Configured Donator role {} was not found".format(role_id))
            has_role = role_id in current_role_ids
            if rule["should_have"] and not has_role:
                await member.add_roles(role)
                _record_role_action(action, role_id, "Assign")
            elif not rule["should_have"] and has_role and (rule["mode"] == "BalanceBased" or not rule["enabled"]):
                await member.remove_roles(role)
                _record_role_action(action, role_id, "Remove")

        action = BoostyDiscordAction.query.get(action_id)
        action.status = DISCORD_PROCESSED
        action.processed_at = time_utcnow()
        action.last_error = None
        db_hub.session.commit()
    except Exception as exc:
        db_hub.session.rollback()
        action = BoostyDiscordAction.query.get(action_id)
        if action is None:
            logger.exception("Boosty Discord action %s disappeared during synchronization", action_id)
            return
        if action.attempts == 0:
            action.attempts = 1
        action.status = DISCORD_FAILED
        action.last_error = str(exc)
        if action.operation_id:
            db_hub.session.add(BoostyProcessingEvent(
                operation_id=action.operation_id,
                event="DiscordRoleError",
                message=str(exc),
                details={"actionId": action.id, "guildId": action.guild_id},
            ))
        try:
            queue_event("boosty.discord.role.error", {
                "actionId": action.id,
                "accountId": action.account_id,
                "guildId": action.guild_id,
                "error": str(exc),
            }, action.operation_id)
        except Exception:
            logger.exception("Failed to queue Discord error webhook for action %s", action_id)
        db_hub.session.commit()
        logger.exception("Boosty Discord synchronization failed for action %s", action_id)


def retry_discord_action(action):
    action.status = DISCORD_PENDING
    action.attempts = 0
    action.last_error = None
    db_hub.session.commit()
    _synchronize_roles(action.id, True)


def queue_player_role_sync(player_id):
    """Refresh only the player whose balance or forum subscription changed."""
    from .models import BoostyAccountLink
    if not get_settings().get("boosty_discord_sync_enabled"):
        return
    account_ids = [row[0] for row in BoostyAccountLink.query.with_entities(
        BoostyAccountLink.account_id).filter_by(player_id=player_id).all()]
    for account_id in account_ids:
        queue_account_role_sync(account_id, include_donator=True)
    if not account_ids and catalogue_ready():
        queue_forum_player_role_sync(player_id)


def notify_player_role_change(player_id):
    try:
        queue_player_role_sync(player_id)
    except Exception:
        logger.exception("Failed to enqueue Boosty role update for player %s", player_id)


def queue_changed_balance_roles(limit=50):
    """Refresh previously tracked roles after balance/subscription changes.

    Game-side balance writes bypass forum notifications. Compare local state
    to successful role actions, including forum players without a Boosty link.
    Only a changed, previously tracked role can enqueue a Discord request.
    """
    rules = [rule for rule in donator_rules(get_settings()) if rule["mode"] == "BalanceBased"]
    ready = catalogue_ready()
    mappings = BoostyDiscordRoleMapping.query.all() if ready else []
    if not rules and not mappings:
        return 0
    links = BoostyAccountLink.query.all()
    players = {link.player_id: link.player for link in links if link.player}
    accounts = {}
    for link in links:
        accounts.setdefault(link.player_id, []).append(link.account_id)
    if ready:
        tracked_ids = [row[0] for row in BoostyDiscordAction.query.with_entities(BoostyDiscordAction.player_id)
            .filter(BoostyDiscordAction.player_id.isnot(None), BoostyDiscordAction.status == DISCORD_PROCESSED,
                BoostyDiscordAction.action.in_(("Assign", "Remove"))).distinct().all()]
        if tracked_ids:
            players.update({player.id: player for player in Player.query.filter(Player.id.in_(tracked_ids)).all()})
    changed = set()
    for player_id, player in players.items():
        balance = db_hub.session.query(func.sum(PointsTransaction.change)).filter(
            PointsTransaction.player_id == player_id).scalar() or 0
        active = has_active_forum_subscription(player.patron_type_id, player.patron_until_date)
        plan = [(rule["guild_id"], rule["role_id"], bool(rule["enabled"] and
            should_have_donator_role("BalanceBased", False, balance, active))) for rule in rules]
        if ready:
            tier = DonationTier.query.get(player.patron_type_id) if active else None
            available = bool(tier and tier.enabled and tier.deleted_at is None)
            plan.extend((mapping.guild_id, mapping.role_id,
                bool(available and mapping.enabled and mapping.donation_tier_id == tier.id))
                for mapping in mappings)
        identity = []
        if accounts.get(player_id):
            identity.append(BoostyDiscordAction.account_id.in_(accounts[player_id]))
        if ready:
            identity.append(BoostyDiscordAction.player_id == player_id)
        for guild_id, role_id, desired in plan:
            latest = BoostyDiscordAction.query.filter(or_(*identity)).filter_by(
                guild_id=guild_id, role_id=role_id, status=DISCORD_PROCESSED
            ).filter(BoostyDiscordAction.action.in_(("Assign", "Remove"))).order_by(BoostyDiscordAction.id.desc()).first()
            if latest and desired != (latest.action == "Assign"):
                changed.add(player_id)
                break
        if len(changed) >= limit:
            break
    for player_id in changed:
        queue_player_role_sync(player_id)
    return len(changed)


def queue_forum_player_role_sync(player_id):
    """Update only the player whose own subscription/balance just changed."""
    player = Player.query.get(player_id)
    if player is None or not player.discord_user_id:
        return []
    guild_ids = {row[0] for row in BoostyDiscordRoleMapping.query.with_entities(BoostyDiscordRoleMapping.guild_id).distinct().all()}
    guild_ids.update(rule["guild_id"] for rule in donator_rules())
    actions = []
    for guild_id in guild_ids:
        if BoostyDiscordAction.query.filter_by(player_id=player_id, guild_id=guild_id, action="Sync", status=DISCORD_PENDING).first():
            continue
        action = BoostyDiscordAction(player_id=player_id, discord_user_id=str(player.discord_user_id), guild_id=guild_id, action="Sync", status=DISCORD_PENDING)
        db_hub.session.add(action)
        db_hub.session.flush()
        actions.append(action.id)
    db_hub.session.commit()
    for action_id in actions:
        _synchronize_roles(action_id, True)
    return actions
