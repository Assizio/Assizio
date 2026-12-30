"""The audit log's hash chain: sealing and verification (#541, 3.13.0; docs/AUDIT-INTEGRITY-SPEC.md).

The database already refuses to edit or delete an audit row (migration 0067). The chain makes a change that gets round
that visible. Each row, once sealed, has a ``seal_seq`` (1, 2, 3 ... with no gaps), the ``row_hash`` of the row before it
(``prev_hash``) and its own ``row_hash``: SHA-256 over its content, its ``prev_hash`` and its ``seal_seq``.

Inserts stay plain and fast. A row is sealed later, by ``seal`` (the worker runs it every five minutes), under one
advisory lock so two sealers never hand out the same number. A row that commits late is simply sealed later.

A person's erasure (#498) rewrites rows it must. Those rows keep their place in the chain (their ``row_hash`` is not
recomputed) and carry ``erased_at``. ``verify`` checks their position, not their text, and checks that an erasure event
written in the same transaction lists each of them.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import bindparam, func, select, text, update
from sqlalchemy.orm import Session

from app.models import AuditEvent
from app.platform.services.lock_ids import AUDIT_SEAL_LOCK_ID

GENESIS = "0" * 64  # the prev_hash of the first row
BATCH = 2000
# Every column the hash covers. tests/test_audit_chain.py fails when the model gains a column that is in neither list.
CONTENT_COLUMNS = ("id", "at", "actor", "action", "entity_type", "entity_id", "summary", "changes")
CHAIN_COLUMNS = ("seal_seq", "prev_hash", "row_hash", "erased_at")
ERASED_IDS_KEY = "audit_rows_erased"  # in the erasure event's changes: [[first id, last id], ...]
MAX_PROBLEMS = 20


def row_hash(row: Any, seal_seq: int, prev_hash: str) -> str:
    """SHA-256 over the canonical form (JSON, sorted keys, no spaces) of the row's content, its sequence and its link."""
    payload = {name: getattr(row, name) for name in CONTENT_COLUMNS}
    payload["at"] = payload["at"].isoformat() if payload["at"] is not None else None
    payload["seal_seq"] = seal_seq
    payload["prev_hash"] = prev_hash
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def ranges_of(ids: list[int]) -> list[list[int]]:
    """[3, 4, 5, 9] becomes [[3, 5], [9, 9]]: the erasure event lists the rows it rewrote this way."""
    out: list[list[int]] = []
    for i in sorted(set(ids)):
        if out and i == out[-1][1] + 1:
            out[-1][1] = i
        else:
            out.append([i, i])
    return out


def _content_columns():
    return [getattr(AuditEvent, name) for name in CONTENT_COLUMNS]


def _seal_batch(db: Session, batch: int) -> int:
    db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": AUDIT_SEAL_LOCK_ID})
    last = db.execute(select(AuditEvent.seal_seq, AuditEvent.row_hash).where(AuditEvent.seal_seq.is_not(None))
                      .order_by(AuditEvent.seal_seq.desc()).limit(1)).first()
    seq, prev = (last[0], last[1]) if last else (0, GENESIS)
    rows = db.execute(select(*_content_columns()).where(AuditEvent.seal_seq.is_(None))
                      .order_by(AuditEvent.id).limit(batch).with_for_update()).all()
    values = []
    for row in rows:
        seq += 1
        digest = row_hash(row, seq, prev)
        values.append({"b_id": row.id, "b_seq": seq, "b_prev": prev, "b_hash": digest})
        prev = digest
    if values:
        table = AuditEvent.__table__
        db.execute(update(table).where(table.c.id == bindparam("b_id"))
                   .values(seal_seq=bindparam("b_seq"), prev_hash=bindparam("b_prev"), row_hash=bindparam("b_hash")),
                   values)
    return len(values)


def seal(db: Session, batch: int = BATCH, max_rows: int | None = None) -> int:
    """Seal the unsealed rows, oldest id first, and return how many. Commits after every batch (it takes the sealer's
    lock, which a commit releases), so call it on a session with nothing else pending. ``max_rows`` stops after at least
    that many (a worker run seals a bounded amount; a register with a long log is sealed over a few runs)."""
    total = 0
    while True:
        done = _seal_batch(db, batch)
        db.commit()
        total += done
        if done < batch or (max_rows is not None and total >= max_rows):
            return total


def pending(db: Session) -> int:
    return db.query(func.count(AuditEvent.id)).filter(AuditEvent.seal_seq.is_(None)).scalar() or 0


# ------------------------------------------------------------------ verification
@dataclass
class Report:
    sealed: int = 0
    pending: int = 0
    erased: int = 0
    head_seq: int = 0
    head_hash: str = GENESIS
    problems: list[str] = field(default_factory=list)
    more_problems: int = 0

    @property
    def ok(self) -> bool:
        return not self.problems

    def problem(self, message: str) -> None:
        if len(self.problems) < MAX_PROBLEMS:
            self.problems.append(message)
        else:
            self.more_problems += 1

    def lines(self) -> list[str]:
        facts = (f"{self.sealed} row(s) sealed, {self.pending} pending sealing, {self.erased} erased "
                 f"(checked by position, not content)")
        head = f"chain head: seal {self.head_seq}, hash {self.head_hash}"
        if self.ok:
            return [f"audit-verify: ok - {facts}", head]
        out = [f"audit-verify: PROBLEM - {facts}", f"first problem: {self.problems[0]}"]
        out += [f"also: {p}" for p in self.problems[1:]]
        if self.more_problems:
            out.append(f"and {self.more_problems} more")
        return out + [head]


def _extract_erasure_ranges(changes: object) -> list[tuple[int, int]]:
    """Return validated inclusive (lo, hi) id pairs from an erasure event's changes payload."""
    listed = changes.get(ERASED_IDS_KEY) if isinstance(changes, dict) else None
    if not isinstance(listed, list):
        return []
    out: list[tuple[int, int]] = []
    for item in listed or []:
        if (isinstance(item, list) and len(item) == 2
                and all(type(n) is int for n in item) and item[0] <= item[1]):
            out.append((item[0], item[1]))
    return out


def verify(db: Session, seal_first: bool = True, expect_head: str | None = None) -> Report:
    """Walk the chain by ``seal_seq``. Seals what is waiting first (``seal_first``), so a clean register reports 0 pending.

    Checks that the sequence starts at 1 and has no gap, that each ``prev_hash`` is the previous row's ``row_hash``
    (the first is ``GENESIS``), that every row not erased still hashes to its ``row_hash``, that every erased row is
    listed by a later, sealed, non-erased, hash-verified erasure event (#1064), and that no row is half-sealed.
    ``expect_head`` is a ``row_hash`` recorded earlier (the report prints the head): a chain that no longer holds it
    has lost rows from its end, which the links alone cannot show."""
    if seal_first:
        seal(db)
    report = Report(pending=pending(db))
    half = db.query(func.count(AuditEvent.id)).filter(AuditEvent.seal_seq.is_(None)).filter(
        (AuditEvent.prev_hash.is_not(None)) | (AuditEvent.row_hash.is_not(None))).scalar() or 0
    if half:
        report.problem(f"{half} row(s) carry a hash but no sequence number")
    valid_windows: list[tuple[int, int, int, int]] = []  # (lo, hi, event_id, event_seal_seq)
    erased_rows: list[tuple[int, int, str]] = []  # (row_id, row_seal_seq, where)
    columns = [*_content_columns(), AuditEvent.seal_seq, AuditEvent.prev_hash, AuditEvent.row_hash, AuditEvent.erased_at]
    expected_seq, last_hash, seen_head = 1, GENESIS, expect_head is None
    stream = db.execute(select(*columns).where(AuditEvent.seal_seq.is_not(None)).order_by(AuditEvent.seal_seq)
                        .execution_options(yield_per=5000))
    for row in stream:
        where = f"row {row.id} (seal {row.seal_seq})"
        if row.seal_seq != expected_seq:
            if row.seal_seq > expected_seq:
                report.problem(f"{where}: the sequence jumps from {expected_seq - 1} to {row.seal_seq}; "
                               f"{row.seal_seq - expected_seq} row(s) are missing")
            else:
                report.problem(f"{where}: out of order (expected seal {expected_seq})")
        if row.prev_hash != last_hash:
            report.problem(f"{where}: does not follow the row before it (its link does not match that row's hash)")
        if row.row_hash is None:
            report.problem(f"{where}: sealed without a hash")
        elif row.erased_at is not None:
            report.erased += 1
            erased_rows.append((row.id, row.seal_seq, where))
        elif row_hash(row, row.seal_seq, row.prev_hash or "") != row.row_hash:
            report.problem(f"{where}: its content no longer matches its hash (the row was edited)")
        elif row.action == "erase" and row.entity_type == "person":
            # Only sealed, non-erased, hash-verified erasure events may justify earlier erased rows (#1064).
            for lo, hi in _extract_erasure_ranges(row.changes):
                valid_windows.append((lo, hi, row.id, row.seal_seq))
        if row.row_hash is not None and row.row_hash == expect_head:
            seen_head = True
        expected_seq = row.seal_seq + 1
        last_hash = row.row_hash or ""
        report.sealed += 1
        report.head_seq, report.head_hash = row.seal_seq, row.row_hash or ""
    for row_id, row_seq, where in erased_rows:
        if not any(lo <= row_id <= hi and ev_id > row_id and ev_seq > row_seq
                   for lo, hi, ev_id, ev_seq in valid_windows):
            report.problem(f"{where}: marked erased, but no erasure event lists it")
    if not seen_head:
        report.problem("the chain no longer contains the head hash that was expected (rows were removed from its end)")
    return report
