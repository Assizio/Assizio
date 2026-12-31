"""The public adapter works with a scoped SQL query without a second filter parser."""
from datetime import date

import pytest
from sqlalchemy import Date, cast, select
from starlette.datastructures import QueryParams

from app.models import Asset
from app.register.services import list_filters as lf

FIELDS = [
    lf.Field("name", "Name", "text", Asset.name),
    lf.Field("model", "Model", "text", Asset.model),
    lf.Field("id", "ID", "number", Asset.id),
    lf.Field("date", "Date", "date", cast(Asset.warranty_end, Date)),
    lf.Field("stage", "Stage", "choice", Asset.lifecycle_stage, [("in_use", "In use")]),
    lf.Field("found", "Found", "boolean", Asset.discovered),
]


def term(key, op, *values):
    return dict(field=key, op=op, values=list(values))


def group(*children, match="all"):
    return dict(match=match, children=list(children))


def params(*children):
    return QueryParams({"expr": lf.encode(dict(v=1, root=group(*children)))})


def test_adapter(db, make_asset):
    day = date(2026, 12, 12)
    a = make_asset(name="LON-*%_", model=None, warranty_end=day)
    b = make_asset(name="Lon-a22", model="tool", warranty_end=date(2026, 12, 11))
    c = make_asset(name="PAR-04", model="  ", warranty_end=date(2026, 12, 10))

    def ids(*conditions):
        expr = lf.parse(params(*conditions), FIELDS)
        return set(db.scalars(select(Asset.id).where(lf.predicate(expr, FIELDS, day))))

    assert ids(term("name", "matches", r"lon-\*??")) == {a.id}
    assert ids(term("name", "contains", "*%_")) == {a.id}
    assert ids(term("name", "matches", "LON-*")) == {a.id, b.id}
    # Canonical NULL/blank semantics: negative comparisons include blank/NULL rows.
    assert ids(term("model", "not_contains", "foo")) == {a.id, b.id, c.id}
    assert ids(term("model", "not_contains", "tool")) == {a.id, c.id}
    assert ids(term("model", "not_contains", "tool"), term("model", "not_empty")) == set()
    assert ids(term("model", "empty")) == {a.id, c.id}
    assert ids(term("model", "not_empty")) == {b.id}
    assert ids(term("date", "within", "2")) == {a.id, b.id}
    assert ids(term("date", "between", "2026-12-11", "2026-12-12")) == {a.id, b.id}
    assert ids(term("id", "between", str(a.id), str(b.id))) == {a.id, b.id}
    assert ids(term("name", "starts_with", "lon"), group(term("model", "empty"),
               term("name", "ends_with", "22"), match="any")) == {a.id, b.id}


@pytest.mark.parametrize("condition", [
    term("name", "eq"), term("name", "matches", "x\\"), term("gone", "empty"),
    term("id", "eq", "NaN"), term("date", "within", "0"), term("found", "contains", "true"),
    term("date", "between", "2026-02-10", "2026-02-01"), term("stage", "is_not", "removed"),
    group(), group(*[term("model", "empty")] * 25), group(group(group(group(term("name", "empty"))))),
    term("name", "eq", "x" * 301), term("name", "eq", " "), term("name", "eq", 3),
])
def test_invalid_condition_never_disappears(condition):
    with pytest.raises(lf.FilterError):
        lf.parse(params(term("model", "empty"), condition), FIELDS)


def test_controls():
    cols = [lf.Column("name", "Name", True), lf.Column("id", "ID")]
    model = lf.controls("example", "/example", QueryParams("columns=id,gone&q=x&page=3&a=1&a=2"),
                        FIELDS, cols, ["name"], 9)
    assert model["selected"] == ["name", "id"]
    assert model["hidden"] == [("a", "1"), ("a", "2")]
    assert model["count"] == 9
    assert model["fields"][4]["choices"] == [{"value": "in_use", "label": "In use"}]
