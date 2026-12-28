"""Search and page only eligible link targets. Recheck eligibility when the form is submitted."""
from sqlalchemy import or_, select

from app.models import Asset, ContractAsset, TeamMember, User
from app.register.services.assets import like_pattern
from app.register.services.search_scope import scope_for


def page(params):
    raw = params.get("pick_page", "")
    return max(1, int(raw)) if raw.isascii() and raw.isdigit() and len(raw) <= 7 else 1


def _results(query, params):
    current = page(params)
    rows = query.offset((current - 1) * 25).limit(26).all()
    return dict(pick_q=params.get("pick_q", ""), pick_page=current, pick_more=len(rows) > 25,
                candidates=rows[:25])


def assets_for(db, user, params, *, source=None, contract=None):
    scope = scope_for(user)
    query = scope.restrict("asset", db.query(Asset.id, Asset.asset_tag, Asset.name))
    query = query.filter(Asset.merged_into_asset_id.is_(None))
    if source is not None:
        query = query.filter(Asset.id != source.id, Asset.company_id == source.company_id)
    if contract is not None:
        linked = select(ContractAsset.asset_id).where(ContractAsset.contract_id == contract.id)
        query = query.filter(Asset.company_id == contract.company_id, Asset.id.not_in(linked))
    if needle := params.get("pick_q", "").strip():
        query = query.filter(or_(*(col.ilike(like_pattern(needle[:300]), escape="\\")
                                   for col in (Asset.asset_tag, Asset.name, Asset.serial_number, Asset.hostname))))
    return _results(query.order_by(Asset.asset_tag, Asset.id), params)


def people_for(db, user, params, team):
    members = select(TeamMember.user_id).where(TeamMember.team_id == team.id)
    query = db.query(User.id, User.display_name, User.email).filter(
        User.is_active.is_(True), User.company_id == user.company_id, User.id.not_in(members))
    if needle := params.get("pick_q", "").strip():
        pattern = like_pattern(needle[:254])
        query = query.filter(or_(User.display_name.ilike(pattern, escape="\\"), User.email.ilike(pattern, escape="\\")))
    return _results(query.order_by(User.display_name, User.email, User.id), params)
