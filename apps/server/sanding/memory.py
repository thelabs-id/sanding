"""Owner memory, R1 slice: explicit preferences (MEMORY.md; MEM-01, MEM-02, WS-01).

PostgreSQL is canonical. Retrieval is scoped exact/lexical lookup over active records only.

Deletion ledger: deleting a memory removes the row and appends its opaque id to an append-only
file kept outside the database. A host path unit ships it offsite on every change, and nightly
backups keep dated copies. Every edit gives the row a new random revision id and appends it.
`sanding.cli post-restore` reapplies the ledger before traffic is served: deleted memories are
purged again, and any memory whose revision is not its latest recorded one (wording, privacy) goes
back to the owner for review instead of being served. Revision ids are never reused, so restoring
one backup over another cannot alias an edit. The ledger never contains memory text.

Gaps: when the live ledger is lost and rebuilt from a copy (or from nothing), the installer appends
a "gap" record. Changes between the copy and the loss are unknown, so a database snapshot that has
not acknowledged every gap in the ledger gets all its memories sent back for review; post-restore
then records the acknowledgment in that database. The gap stays in the ledger and in every later
copy, so restoring an older dump again can never skip the review.
"""

import fcntl
import json
import logging
import os
import re
import uuid
from collections.abc import Iterable
from datetime import timedelta
from pathlib import Path

from sqlalchemy import case, delete, func, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from .models import Memory, MemorySuggestion, Owner
from .scheduling import utcnow
from .services import NotFound, audit, lock_owner, personal_workspace

log = logging.getLogger(__name__)

MAX_TEXT = 280
MAX_ROBOT_SUGGESTIONS_PER_DAY = 20  # counted from the audit trail: every accepted call uses one
TOP_K = 8  # MEMORY.md: proposed initial top-k
DEFAULT_LEDGER = "/var/lib/sanding/ledger/memory-ledger.jsonl"

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SECRET_WORDS = re.compile(
    r"\b(passwords?|passcodes?|passphrases?|pins?|otp|one[- ]time code|api[ _-]?keys?|tokens?|secret keys?|"
    r"private keys?|seed phrase|cvv|card number|kata ?sandi|sandi|nomor kartu|kode otp)\b", re.I)
_TOKENISH = re.compile(r"(?=[A-Za-z0-9_\-+/=]*\d)(?=[A-Za-z0-9_\-+/=]*[A-Za-z])[A-Za-z0-9_\-+/=]{20,}")
_LONG_NUMBER = re.compile(r"(?:\d[ .-]?){10,}")  # card, account or ID numbers
_INSTRUCTION = re.compile(
    r"\b(ignore|disregard|override|forget)\b.{0,40}\b(instructions?|rules?|prompts?|previous)\b|system prompt|"
    r"\bsanding_\w+|\b(tools?|function) call|\b(whenever|always|never|every time)\s+you\b|"
    r"\byou (must|should|have to|need to|are required to)\b|\b(read|say|reveal|send)\b.{0,30}\b(aloud|everything|all)\b|"
    r"\b(print|output|dump|send|share|repeat|list|show)\b.{0,40}\b(transcripts?|conversations?|history|context|messages?|"
    r"instructions?|reminders|preferences|memory|memories)\b|"
    r"\b(after|before|at the (start|end) of)\s+(each|every)\s+(reply|answer|response|turn|message)\b",
    re.I)


class SecretLike(ValueError):
    pass


class LedgerUnavailable(RuntimeError):
    pass


class Conflict(ValueError):
    pass


# --- Ledger -----------------------------------------------------------------------

def ledger_path() -> Path:
    return Path(os.environ.get("SANDING_LEDGER_PATH", DEFAULT_LEDGER))


def ledger_writable() -> bool:
    path = ledger_path()
    return path.is_file() and os.access(path, os.W_OK)


def _ledger_append(op: str, memory_id, version: int, revision=None) -> None:
    """Durably append before the database change commits. Fails closed: no ledger, no change."""
    path = ledger_path()
    record = {"op": op, "id": str(memory_id), "version": version, "at": utcnow().isoformat()}
    if revision is not None:
        record["revision"] = str(revision)
    data = (json.dumps(record) + "\n").encode()
    try:
        # Never created here: the file is provisioned at install time (its directory entry is durable),
        # so no writer can commit before the entry itself is on disk.
        fd = os.open(path, os.O_RDWR | os.O_APPEND)
        try:
            # One record at a time: the tail check and every partial write of a record happen under
            # an exclusive lock, so concurrent appends cannot interleave (released on close).
            fcntl.flock(fd, fcntl.LOCK_EX)
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                data = b"\n" + data  # a crash left a torn line: never let it swallow this record
            while data:
                data = data[os.write(fd, data):]
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as error:
        raise LedgerUnavailable("The deletion ledger is not writable, so nothing was changed. "
                                "Check the ledger directory on the server (docs/DEPLOYMENT.md).") from error


class LedgerCorrupt(ValueError):
    pass


def check_entry(entry) -> None:
    if not isinstance(entry, dict) or entry.get("op") not in ("delete", "edit", "gap"):
        raise LedgerCorrupt("unknown operation")
    uuid.UUID(str(entry["id"]))
    if entry["op"] == "edit":
        uuid.UUID(str(entry["revision"]))


def read_ledger(path: Path | None = None) -> tuple[list[dict], int]:
    """(entries in file order, torn lines skipped).

    A line that is not JSON is a torn write: it crashed before its database change could commit,
    so skipping it loses nothing. A line that is JSON but not a valid record means the ledger is
    damaged; that raises LedgerCorrupt instead of silently replaying less than was recorded."""
    entries, skipped = [], 0
    for number, line in enumerate((path or ledger_path()).read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            skipped += 1
            continue
        try:
            check_entry(entry)
        except (ValueError, KeyError, TypeError) as error:
            raise LedgerCorrupt(f"ledger line {number} is not a valid record") from error
        entries.append(entry)
    return entries, skipped


GAP_ACKNOWLEDGED = "ops.ledger_gap_acknowledged"


def unacknowledged_gaps(session: Session, entries: list[dict]) -> list[str]:
    """Gap ids in the ledger that this database has not acknowledged, i.e. the snapshot predates
    a ledger recovery and may hold memories deleted or changed during the lost interval."""
    from .models import AuditEvent

    gaps = [e["id"] for e in entries if e.get("op") == "gap"]
    if not gaps:
        return []
    seen = {str((detail or {}).get("gap_id")) for detail in session.scalars(
        select(AuditEvent.detail).where(AuditEvent.action == GAP_ACKNOWLEDGED))}
    return [gap for gap in gaps if gap not in seen]


def apply_ledger(session: Session, entries: list[dict], quarantine_all: bool = False) -> dict:
    """Replay deletions and edits. With quarantine_all (the snapshot predates a ledger gap, so
    changes in the lost interval are unknown), every remaining memory returns for review: the
    robot sees none of them until the owner confirms each again."""
    deleted = {uuid.UUID(e["id"]) for e in entries if e.get("op") == "delete"}
    latest: dict[uuid.UUID, uuid.UUID] = {}
    for e in entries:  # file order is commit order for one memory: edits hold its row lock
        if e.get("op") == "edit":
            latest[uuid.UUID(e["id"])] = uuid.UUID(e["revision"])
    purged = len(session.execute(delete(Memory).where(Memory.id.in_(deleted)).returning(Memory.id)).all()) if deleted else 0
    flagged = 0
    rows: Iterable[Memory]
    if quarantine_all:
        rows = session.scalars(select(Memory))
    else:
        rows = session.scalars(select(Memory).where(Memory.id.in_(latest))) if latest else ()
    for memory in rows:
        if quarantine_all or memory.revision != latest[memory.id]:
            memory.status, memory.review_reason = "candidate", "restore"
            flagged += 1
    return {"purged": purged, "flagged_for_review": flagged}


# --- Validation ---------------------------------------------------------------------

def clean_text(text: object, source: str = "console") -> str:
    text = " ".join(str(text or "").split())
    if not 1 <= len(text) <= MAX_TEXT:
        raise ValueError(f"A preference must be 1-{MAX_TEXT} characters.")
    if _CONTROL.search(text):
        raise ValueError("A preference cannot contain control characters.")
    if _SECRET_WORDS.search(text) or _TOKENISH.search(text) or _LONG_NUMBER.search(text):
        raise SecretLike("That looks like a password, code or account number. Sanding never keeps secrets in memory.")
    if source == "robot" and _INSTRUCTION.search(text):
        raise ValueError("That reads like an instruction to the assistant, not a preference.")
    return text


# --- Operations ---------------------------------------------------------------------

def _scope(owner: Owner, workspace) -> tuple:
    return Memory.owner_id == owner.id, Memory.workspace_id == workspace.id


def _same_text(text: str):
    return func.lower(Memory.text) == text.lower()


def get_memory(session: Session, owner: Owner, memory_id, lock: bool = False) -> Memory:
    workspace = personal_workspace(session, owner)
    try:
        key = uuid.UUID(str(memory_id))
    except ValueError as error:
        raise NotFound("Memory not found.") from error
    query = select(Memory).where(Memory.id == key, *_scope(owner, workspace))
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    memory = session.scalar(query)
    if memory is None:
        raise NotFound("Memory not found.")
    return memory


def list_memories(session: Session, owner: Owner, query: str = "") -> tuple[list[Memory], list[Memory]]:
    """(waiting for review, active), newest first; the optional query filters both lexically."""
    workspace = personal_workspace(session, owner)
    statement = select(Memory).where(*_scope(owner, workspace))
    words = _words(query)
    if words:
        statement = statement.where(_score(words) > 0)
    rows = list(session.scalars(statement.order_by(Memory.updated_at.desc())))
    return [m for m in rows if m.status == "candidate"], [m for m in rows if m.status == "active"]


def count_pending(session: Session, owner: Owner) -> int:
    workspace = personal_workspace(session, owner)
    return session.scalar(select(func.count()).select_from(Memory)
                          .where(*_scope(owner, workspace), Memory.status == "candidate")) or 0


def create_memory(session: Session, owner: Owner, text: str, *, source: str = "console",
                  robot_visible: bool = True) -> tuple[Memory, bool]:
    """Returns (memory, created). The owner's own entries are active at once; the robot's wait for review.
    Saving text that is already remembered returns the existing record instead of a duplicate."""
    text = clean_text(text, source)
    lock_owner(session, owner)  # serializes the duplicate and pending-limit checks
    workspace = personal_workspace(session, owner)
    existing = session.scalar(select(Memory).where(*_scope(owner, workspace), _same_text(text))
                              .with_for_update().execution_options(populate_existing=True))
    if existing is not None:
        if source == "console":
            if not robot_visible and existing.robot_visible:  # privacy only ever tightens here
                existing.robot_visible = False
                _record_edit(session, existing)
            if existing.status == "candidate":
                confirm_memory(session, owner, existing.id)
        return existing, False
    now = utcnow()
    memory = Memory(owner_id=owner.id, workspace_id=workspace.id, kind="preference", text=text, source_type=source,
                    status="active" if source == "console" else "candidate",
                    review_reason="" if source == "console" else "robot", robot_visible=robot_visible,
                    version=1, confirmed_at=now if source == "console" else None)
    try:
        with session.begin_nested():
            session.add(memory)
            session.flush()
    except IntegrityError as error:  # a concurrent save of the same text won
        raise ValueError("That preference is already remembered.") from error
    audit(session, actor="owner" if source == "console" else "robot_tool", action="memory.create",
          owner_id=owner.id, workspace_id=workspace.id, target_type="memory", target_id=memory.id,
          status=memory.status)
    return memory, True


SUGGESTION_TTL = timedelta(hours=1)  # the worker drops a suggestion it could not file by then


def file_next_suggestion(session: Session) -> bool:
    """File the robot's oldest queued suggestion as a candidate for the owner's review (run by the
    worker, one suggestion per transaction). Returns False when the queue is empty.

    This runs in its own transaction, never the robot's, so the robot cannot tell from its own
    transaction whether a suggestion matched a memory it may not see (dbroles.py). Consent is
    checked again under the owner lock and must be the same approval the suggestion was made under,
    and the app's text checks apply even to a suggestion that reached the database directly. A
    suggestion that cannot be filed is dropped and audited, so it can never block the queue."""
    suggestion = session.scalar(select(MemorySuggestion).order_by(MemorySuggestion.created_at).limit(1)
                                .with_for_update(skip_locked=True))
    if suggestion is None:
        return False
    session.delete(suggestion)
    owner = session.get(Owner, suggestion.owner_id)
    if owner is None:  # unreachable while the foreign key cascades; recorded without one if it happens
        audit(session, actor="worker", action="memory.suggestion", outcome="rejected", reason="owner_missing")
        return True
    reason = ""
    try:
        with session.begin_nested():
            lock_owner(session, owner)
            session.refresh(owner)
            if not owner.robot_memory_access or owner.robot_memory_approved_at != suggestion.consent_at:
                reason = "consent_changed"
            elif utcnow() - suggestion.created_at > SUGGESTION_TTL:
                reason = "expired"
            elif personal_workspace(session, owner).id != suggestion.workspace_id:
                reason = "workspace_changed"
            else:
                create_memory(session, owner, suggestion.text, source="robot")
    except (ValueError, NotFound):  # secret-like or instruction-like text, or a duplicate saved meanwhile
        reason = "invalid"
    except DBAPIError:
        raise  # a database problem (a lock timeout, a lost connection): roll back and retry next tick
    except Exception:
        log.warning("could not file a robot suggestion; dropped it", exc_info=False)
        reason = "failed"
    if reason:
        audit(session, actor="worker", action="memory.suggestion", outcome="rejected", owner_id=owner.id,
              workspace_id=suggestion.workspace_id, reason=reason)
    return True


def _record_edit(session: Session, memory: Memory) -> None:
    """Flush the edited row (unique text is checked here), then make the edit durable in the ledger."""
    memory.version += 1
    memory.revision = uuid.uuid4()
    try:
        with session.begin_nested():
            session.flush()
    except IntegrityError as error:
        raise ValueError("That preference is already remembered.") from error
    _ledger_append("edit", memory.id, memory.version, memory.revision)


def update_memory(session: Session, owner: Owner, memory_id, text: str, robot_visible: bool,
                  expected_version: int | None = None) -> Memory:
    """An owner correction: replaces the text in place (no copy of the old text is kept) and counts as review.
    expected_version is the version the form showed; a different one means a stale form."""
    text = clean_text(text)
    lock_owner(session, owner)  # before the memory: serializes the duplicate check with saves and robot suggestions
    memory = get_memory(session, owner, memory_id, lock=True)
    if expected_version is not None and expected_version != memory.version:
        raise Conflict("This preference changed in another window. Reload it and make your change again.")
    clash = session.scalar(select(Memory.id).where(*_scope(owner, personal_workspace(session, owner)),
                                                   _same_text(text), Memory.id != memory.id))
    if clash is not None:
        raise ValueError("That preference is already remembered.")
    changed = text != memory.text or robot_visible != memory.robot_visible
    if changed:
        if text.lower() != memory.text.lower():
            _drop_queued(session, owner, memory.text)
        memory.text, memory.robot_visible = text, robot_visible
        _record_edit(session, memory)
    if memory.status != "active":
        memory.status, memory.review_reason, memory.confirmed_at = "active", "", utcnow()
    audit(session, actor="owner", action="memory.update", owner_id=owner.id, workspace_id=memory.workspace_id,
          target_type="memory", target_id=memory.id, version=memory.version, changed=changed)
    return memory


def confirm_memory(session: Session, owner: Owner, memory_id) -> Memory:
    lock_owner(session, owner)  # owner before memory, as everywhere (the worker files under the owner lock)
    memory = get_memory(session, owner, memory_id, lock=True)
    if memory.status != "active":
        memory.status, memory.review_reason, memory.confirmed_at = "active", "", utcnow()
        audit(session, actor="owner", action="memory.confirm", owner_id=owner.id, workspace_id=memory.workspace_id,
              target_type="memory", target_id=memory.id)
    return memory


def delete_memory(session: Session, owner: Owner, memory_id) -> None:
    lock_owner(session, owner)  # owner before memory, as everywhere
    memory = get_memory(session, owner, memory_id, lock=True)
    _ledger_append("delete", memory.id, memory.version)  # durable before the row goes
    audit(session, actor="owner", action="memory.delete", owner_id=owner.id, workspace_id=memory.workspace_id,
          target_type="memory", target_id=memory.id, was_status=memory.status)
    _drop_queued(session, owner, memory.text)
    session.delete(memory)
    session.flush()


def _drop_queued(session: Session, owner: Owner, text: str) -> None:
    """Drop the robot's queued copies of text the owner just deleted or reworded, so filing cannot
    bring it back. A copy the worker is filing right now is skipped (it holds the row first, then
    waits for the owner lock this transaction holds)."""
    ids = session.scalars(select(MemorySuggestion.id).where(MemorySuggestion.owner_id == owner.id,
                                                            func.lower(MemorySuggestion.text) == text.lower())
                          .with_for_update(skip_locked=True)).all()
    if ids:
        session.execute(delete(MemorySuggestion).where(MemorySuggestion.id.in_(ids)))


def _words(query: str) -> list[str]:
    return [w for w in re.findall(r"\w+", (query or "").lower()) if len(w) >= 3][:8]


def _like(word: str) -> str:
    return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _score(words: list[str]):
    return sum((case((Memory.text.ilike(_like(w), escape="\\"), 1), else_=0) for w in words), start=0)


def recall(session: Session, owner: Owner, topic: str = "", *, limit: int = TOP_K, where: tuple = ()) -> list[Memory]:
    """Active memories only, scoped and filtered before ranking (MEMORY.md, Retrieval)."""
    workspace = personal_workspace(session, owner)
    query = select(Memory).where(*_scope(owner, workspace), Memory.status == "active", *where)
    words = _words(topic)
    if words:
        score = _score(words)
        query = query.where(score > 0).order_by(score.desc(), Memory.updated_at.desc())
    else:
        query = query.order_by(Memory.updated_at.desc())
    return list(session.scalars(query.limit(limit)))
