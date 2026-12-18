import json
from pathlib import Path
from hub.models import PatronType
from .models import DonationTier
from .catalogue_state import catalogue_ready


def _legacy_tiers():
    from .tier_import import read_legacy_tiers
    from .boosty.settings import get_settings
    root = Path(__file__).resolve()
    source = root.parents[2] / "configs/patron_tiers.cfg"
    tiers = read_legacy_tiers(source) if source.exists() else json.loads((root.parents[5] / "migrations/data/donation_tiers.json").read_text(encoding="utf-8"))
    overrides = json.loads(get_settings().get("boosty_patron_tiers") or "{}")
    ids = {row.type: row.id for row in PatronType.query.all()}
    for tier in tiers:
        tier.update(overrides.get(tier["type"], {}))
        tier["id"] = ids.get(tier["type"])
        tier["enabled"] = True
    return tiers


def get_patron_tiers():
    if not catalogue_ready():
        return _legacy_tiers()
    return [tier.as_dict() for tier in DonationTier.query.filter_by(deleted_at=None, enabled=True)
        .order_by(DonationTier.position.asc(), DonationTier.id.asc()).all()]


def get_patron_tier(tier_id):
    if not tier_id:
        return None
    if not catalogue_ready():
        return next((tier for tier in _legacy_tiers() if tier["id"] == tier_id), None)
    tier = DonationTier.query.get(tier_id)
    return tier.as_dict() if tier else None
