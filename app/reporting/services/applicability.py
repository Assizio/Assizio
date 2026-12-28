"""Eligibility of the missing tool in an inventory comparison.

Only positive evidence of exclusion can remove a row. Custom categories,
unrecognised subtypes and tools with no applicability rule stay visible.
"""
from sqlalchemy import and_, false, func, or_, true

from app import constants
from app.models import Asset
from app.register.services import categories

NON_AGENT_SUBTYPES = frozenset({
    "network device", "peripheral", "removable media", "specialist equipment", "authentication hardware", "iot / ot device",
})
ENDPOINT_SUBTYPES = frozenset({"laptop", "desktop", "mobile device", "tablet"})
CLIENT_OS_MARKERS = ("windows 10", "windows 11", "macos", "mac os", "ios", "ipados", "android")
_PADDING = " \t\r\n\f\v"

RULES = frozenset({"intune", "defender", "vcenter", "azure"})


def _subtype_sql():
    return func.lower(func.btrim(func.coalesce(Asset.subtype, ""), _PADDING))


def _built_ins(db):
    return {key for key, entry in categories.registry(db).entries.items() if entry.built_in}


def _client_only_os(subtype, os_name):
    return and_(
        subtype == "",
        ~os_name.contains("server"),
        or_(*(os_name.contains(m) for m in CLIENT_OS_MARKERS)),
    )


def outside_scope(db, kind: str):
    if kind not in RULES:
        return false()
    built_ins = _built_ins(db)
    subtype = _subtype_sql()
    hardware = Asset.category == "hardware"
    device = Asset.category.in_(constants.DEVICE_CATEGORIES)
    non_device = Asset.category.in_(sorted(built_ins - set(constants.DEVICE_CATEGORIES)))
    non_agent = subtype.in_(sorted(NON_AGENT_SUBTYPES))
    if kind == "defender":
        return or_(non_device, and_(device, non_agent))
    os_name = func.lower(func.coalesce(Asset.os_name, ""))
    if kind == "intune":
        server = or_(subtype == "server", and_(subtype == "", os_name.contains("server")))
        return or_(non_device, Asset.category == "virtual", and_(hardware, or_(non_agent, server)))
    endpoint_hw = and_(
        hardware,
        or_(
            subtype.in_(sorted(ENDPOINT_SUBTYPES)),
            non_agent,
            _client_only_os(subtype, os_name),
        ),
    )
    if kind == "vcenter":
        return or_(non_device, endpoint_hw)
    # azure: exclude non-device/non-cloud built-in categories and physical endpoints/peripherals,
    # keeping virtual machines, cloud resources, servers, custom categories and unrecognised hardware.
    non_azure = Asset.category.in_(sorted(built_ins - set(constants.DEVICE_CATEGORIES) - {"cloud_service"}))
    return or_(non_azure, endpoint_hw)


def unknown(db, kind: str):
    if kind == "defender":
        return Asset.category.not_in(sorted(_built_ins(db)))
    if kind not in RULES:
        return true()
    subtype = _subtype_sql()
    os_name = func.lower(func.coalesce(Asset.os_name, ""))
    if kind == "intune":
        client = and_(subtype == "", or_(*(os_name.contains(m) for m in CLIENT_OS_MARKERS)))
        endpoint = and_(Asset.category == "hardware", or_(subtype.in_(sorted(ENDPOINT_SUBTYPES)), client))
        return and_(~outside_scope(db, kind), ~endpoint)
    server = and_(
        Asset.category == "hardware",
        or_(subtype == "server", and_(subtype == "", os_name.contains("server"))),
    )
    if kind == "vcenter":
        expected = or_(Asset.category == "virtual", server)
        return and_(~outside_scope(db, kind), ~expected)
    expected = or_(Asset.category.in_(("virtual", "cloud_service")), server)
    return and_(~outside_scope(db, kind), ~expected)
