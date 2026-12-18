import datetime
import logging
from dateutil import relativedelta
from sqlalchemy.orm import undefer

from flaskbb.extensions import db_hub, scheduler
from hub.models import Player
from . import actions
from .tiers import get_patron_tier
from .catalogue_state import subscription_renewal_ready
from .renewal import auto_renew_enabled
from .boosty.discord_roles import notify_player_role_change
from .hub.notifications import report_patron_tier_update, notify_user_about_patron_tier_update
from .discord_tasks import update_patron_role

logger = logging.getLogger("donations.patron")


def update_expired_subscription(player_id, today=None):
    """Finish a cancelled period, or atomically pay for its renewal."""
    today = today or datetime.datetime.utcnow().date()
    ready = subscription_renewal_ready()
    query = Player.query.filter_by(id=player_id).populate_existing().with_for_update()
    if ready:
        query = query.options(undefer(Player.patron_auto_renew))
    try:
        player = query.first()
        if player is None or not player.patron_until_date or player.patron_until_date > today:
            db_hub.session.rollback()
            return None
        points_transaction = None
        if player.patron_type_id and auto_renew_enabled(player):
            tier = get_patron_tier(player.patron_type_id)
            if tier and tier["enabled"]:
                reason = f"Подписка патрона уровня {tier['title']}"
                points_transaction = actions.try_charge_points_transaction_and_notify(
                    player, tier["price_opyxes"], reason, commit=False, notify=False)
        if points_transaction is None:
            player.patron_type = None
            player.patron_type_charged = None
            player.patron_until_date = None
        else:
            player.patron_type_charged = player.patron_type
            player.patron_until_date = today + relativedelta.relativedelta(months=1)
        db_hub.session.commit()
        db_hub.session.refresh(player)
        if ready:
            _ = player.patron_auto_renew
        if points_transaction is not None:
            db_hub.session.refresh(points_transaction)
            db_hub.session.expunge(points_transaction)
        db_hub.session.expunge(player)
        return player, points_transaction
    except Exception:
        db_hub.session.rollback()
        raise


@scheduler.task('interval', id='daily_patron_tiers_update', minutes=2, max_instances=1, coalesce=True)
def daily_patron_tiers_update():
    with scheduler.app.app_context():
        today = datetime.datetime.utcnow().date()
        player_ids = [row[0] for row in Player.query.with_entities(Player.id)
            .filter(Player.patron_until_date <= today).all()]
        for player_id in player_ids:
            try:
                result = update_expired_subscription(player_id, today)
                if result is None:
                    continue
                player, points_transaction = result
                # All network notifications happen after the paid state is committed.
                notify_player_role_change(player_id)
                update_patron_role(player)
                if points_transaction is not None:
                    actions.dispatch_points_transaction_notifications(points_transaction)
                report_patron_tier_update(player)
                notify_user_about_patron_tier_update(player)
            except Exception:
                db_hub.session.rollback()
                logger.exception("Failed to update forum subscription for player %s", player_id)
