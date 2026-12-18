"""Automatic renewal is independent of the current paid subscription."""
from sqlalchemy.orm import undefer
from flaskbb.extensions import db_hub
from hub.models import Player
from .catalogue_state import subscription_renewal_ready
from .boosty.role_policy import has_active_forum_subscription


def auto_renew_enabled(player):
    return bool(player.patron_auto_renew) if subscription_renewal_ready() else True


def change_auto_renew(player_id, enabled):
    if not subscription_renewal_ready():
        raise ValueError("Сначала выполните миграцию c72ad18e05f4")
    try:
        query = Player.query.options(undefer(Player.patron_auto_renew)).filter_by(id=player_id)
        player = query.populate_existing().with_for_update().first()
        if player is None or not has_active_forum_subscription(player.patron_type_id, player.patron_until_date):
            raise ValueError("Активная оплаченная подписка не найдена")
        player.patron_auto_renew = bool(enabled)
        db_hub.session.commit()
        db_hub.session.refresh(player)
        # Load the deferred flag before the notification coroutine awaits.
        _ = player.patron_auto_renew
        db_hub.session.expunge(player)
        return player
    except Exception:
        db_hub.session.rollback()
        raise
