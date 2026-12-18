from ..catalogue_state import catalogue_ready
from .models import BoostyDonatorRoleRule


def donator_rules(settings=None):
    if not catalogue_ready():
        from .settings import get_settings
        from .role_policy import donator_rules as legacy_rules
        return legacy_rules(settings or get_settings())
    return [rule.as_dict() for rule in BoostyDonatorRoleRule.query
        .order_by(BoostyDonatorRoleRule.guild_id.asc(), BoostyDonatorRoleRule.id.asc()).all()]
