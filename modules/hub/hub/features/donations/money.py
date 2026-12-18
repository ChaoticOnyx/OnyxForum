import datetime
import math
from typing import Optional, Tuple, List

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

from flaskbb.extensions import db_hub

from hub.models import Player, Issue, MoneyTransaction, MoneyCurrency, DonationType, PointsTransaction, PointsTransactionType
from hub.utils import get_player_by_ckey


def __donation_type_to_description(donation_type):
    if donation_type == "qiwi":
        return "Пожертвование через QIWI"
    elif donation_type == "payeer":
        return "Пожертвование через Payeer"
    elif donation_type == "cryptocurrency":
        return "Пожертвование криптовалютой"
    elif donation_type == "patreon":
        return "Подписка Patreon"
    elif donation_type == "reject_bounty":
        return "Отказ от награды"
    else:
        return donation_type


def get_donation_types():
    donation_types: List[DonationType] = db_hub.session.query(DonationType).all()
    return [str(donation_type.type) for donation_type in donation_types]


def add_donation(dt: datetime.datetime, player: Player, donation: float, donation_type: str, issue_id: Optional[int] = None) \
        -> Tuple[MoneyTransaction, PointsTransaction]:
    assert dt
    assert player
    assert donation
    assert donation_type

    money_transaction = MoneyTransaction()
    money_transaction.datetime = dt
    money_transaction.player = player

    money_transaction.currency = \
        db_hub.session.query(MoneyCurrency).filter(MoneyCurrency.name == "ruble").one_or_none()
    money_transaction.change = donation
    money_transaction.donation_type = \
        db_hub.session.query(DonationType).filter(DonationType.type == donation_type).one_or_none()
    money_transaction.reason = 'Пожертвование игрока'
    if issue_id:
        issue = db_hub.session.query(Issue).filter(Issue.id == issue_id).one_or_none()
        assert issue
        money_transaction.issue = issue

    points_transaction = PointsTransaction()
    points_transaction.player = money_transaction.player
    points_transaction.change = money_transaction.change / 10
    points_transaction.comment = __donation_type_to_description(money_transaction.donation_type.type)
    points_transaction.comment += " (#{})".format(issue_id) if issue_id else ""
    points_transaction.type = \
        db_hub.session.query(PointsTransactionType).filter(PointsTransactionType.type == "donation").one_or_none()

    db_hub.session.add_all([money_transaction, points_transaction])
    db_hub.session.commit()

    db_hub.session.refresh(money_transaction)
    db_hub.session.refresh(points_transaction)
    db_hub.session.expunge_all()

    return money_transaction, points_transaction


def add_money_transaction(change: float, reason: str, player: Optional[Player]):
    assert change
    assert reason

    money_transaction = MoneyTransaction()
    if player:
        money_transaction.player = player

    money_transaction.currency = \
        db_hub.session.query(MoneyCurrency).filter(MoneyCurrency.name == "ruble").one_or_none()
    money_transaction.change = change
    money_transaction.reason = reason

    db_hub.session.add(money_transaction)
    db_hub.session.commit()

    db_hub.session.refresh(money_transaction)
    db_hub.session.expunge_all()

    return money_transaction


def add_points_transaction(
    player: Player,
    change: float,
    reason: str,
    commit: bool = True,
    transaction_type: str = "other",
):
    assert player
    assert change
    assert reason

    points_transaction = PointsTransaction()
    if player:
        points_transaction.player = player
    points_transaction.change = change
    points_transaction.comment = reason
    points_transaction.type = \
        db_hub.session.query(PointsTransactionType).filter(PointsTransactionType.type == transaction_type).one_or_none()
    if points_transaction.type is None:
        points_transaction.type = PointsTransactionType(type=transaction_type)
        db_hub.session.add(points_transaction.type)

    db_hub.session.add(points_transaction)
    if not commit:
        db_hub.session.flush()
        return points_transaction

    try:
        db_hub.session.commit()
    except SQLAlchemyError:
        db_hub.session.rollback()
        raise
    db_hub.session.refresh(points_transaction)
    db_hub.session.expunge_all()

    return points_transaction


def get_current_balance():
    cursor: db_hub.Query = db_hub.session.query(0 + func.sum(MoneyTransaction.change_raw)) \
        .join(MoneyTransaction.currency) \
        .filter(MoneyCurrency.name == "ruble")

    currency: MoneyCurrency = db_hub.session.query(MoneyCurrency).filter(MoneyCurrency.name == "ruble").one_or_none()

    return math.floor(cursor.first()[0] / currency.division or 0)
