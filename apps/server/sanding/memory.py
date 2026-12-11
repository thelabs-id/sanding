"""Owner memory, R1 slice: explicit preferences (MEMORY.md; MEM-01, MEM-02, WS-01).

PostgreSQL is canonical. Retrieval is scoped exact/lexical lookup over active records only.

Deletion ledger: deleting a memory removes the row and appends its opaque id to an append-only
file kept outside the database (and backed up separately, newest copy wins). Edits append the id
and new version. `sanding.cli post-restore` reapplies the ledger before traffic is served: deleted
memories are purged again, and memories restored at an older version than their latest edit go
back to the owner for review instead of being served. The ledger never contains memory text.
"""

import json
import os
import re
import uuid
from pathlib import Path

from sqlalchemy import case, delete, func, select
from sqlalchemy.orm import Session

from .models import Memory, Owner
from .scheduling import utcnow
from .services import NotFound, audit, lock_owner, personal_workspace

MAX_TEXT = 280
MAX_PENDING_FROM_ROBOT = 20
TOP_K = 8  # MEMORY.md: proposed initial top-k
DEFAULT_LEDGER = "/var/lib/sanding/ledger/memory-ledger.jsonl"

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SECRET_WORDS = re.compile(
    r"\b(passwords?|passcodes?|passphrases?|pins?|otp|one[- ]time code|api[ _-]?keys?|tokens?|secret keys?|"
    r"private keys?|seed phrase|cvv|card number|kata ?sandi|sandi|nomor kartu|kode otp)\b", re.I)
_TOKENISH = re.compile(r"(?=[A-Za-z0-9_\-+/=]*\d)(?=[A-Za-z0-9_\-+/=]*[A-Za-z])[A-Za-z0-9_\-+/=]{20,}")
_LONG_NUMBER = re.compile(r"(?:\d[ .-]?){10,}")  # card, account or ID numbers
_INSTRUCTION = re.compile(r"\b(ignore|disregard|override)\b.{0,40}\b(instructions?|rules?|prompts?)\b|system prompt", re.I)


class SecretLike(ValueError):
    pass


class LedgerUnavailable(RuntimeError):
    pass


# --- Ledger -----------------------------------------------------------------------

def ledger_path() -> Path:
    return Path(os.environ.get("SANDING_LEDGER_PATH", DEFAULT_LEDGER))


def ledger_writable() -> bool:
    path = ledger_path()
    return os.access(path if path.exists() else path.parent, os.W_OK)


def _ledger_append(op: str, memory_id, version: int) -> None:
    """Durably append before the database change commits. Fails closed: no ledger, no change."""
    path = ledger_path()
    line = json.dumps({"op": op, "id": str(memory_id), "version": version, "at": utcnow().isoformat()}) + "\n"
    try:
        created = not path.exists()
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        if created:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except OSError as error:
        raise LedgerUnavailable("The deletion ledger is not writable, so nothing was changed. "
                                "Check the ledger directory on the server (docs/DEPLOYMENT.md).") from error


def read_ledger(path: Path | None = None) -> list[dict]:
    """Entries in order. A torn final line (crash mid-write) is skipped."""
    entries = []
    for line in (path or ledger_path()).read_text().splitlines():
        try:
            entry = json.loads(line)
            uuid.UUID(entry["id"])
            entries.append(entry)
        except (ValueError, KeyError, TypeError):
            continue
    return entries


def apply_ledger(session: Session, entries: list[dict]) -> dict:
    deleted = {uuid.UUID(e["id"]) for e in entries if e.get("op") == "delete"}
    latest: dict[uuid.UUID, int] = {}
    for e in entries:
        if e.get("op") == "edit":
            key = uuid.UUID(e["id"])
            latest[key] = max(latest.get(key, 0), int(e.get("version") or 0))
    purged = len(session.execute(delete(Memory).where(Memory.id.in_(deleted)).returning(Memory.id)).all()) if deleted else 0
    flagged = 0
    for memory in session.scalars(select(Memory).where(Memory.id.in_(latest))) if latest else ():
        if memory.version < latest[memory.id]:
            memory.status, memory.review_reason = "candidate", "restore"
            flagged += 1
    return {"purged": purged, "flagged_for_review": flagged}


# --- Validation ---------------------------------------------------------------------

def clean_text(text, source: str = "console") -> str:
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
    rows = select(Memory).where(*_scope(owner, workspace))
    words = _words(query)
    if words:
        rows = rows.where(_score(words) > 0)
    rows = list(session.scalars(rows.order_by(Memory.updated_at.desc())))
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
    existing = session.scalar(select(Memory).where(*_scope(owner, workspace), _same_text(text)))
    if existing is not None:
        if source == "console" and existing.status == "candidate":
            confirm_memory(session, owner, existing.id)
        return existing, False
    if source == "robot":
        pending = session.scalar(select(func.count()).select_from(Memory).where(
            *_scope(owner, workspace), Memory.status == "candidate", Memory.source_type == "robot")) or 0
        if pending >= MAX_PENDING_FROM_ROBOT:
            raise ValueError("Too many preferences are already waiting for review.")
    now = utcnow()
    memory = Memory(owner_id=owner.id, workspace_id=workspace.id, kind="preference", text=text, source_type=source,
                    status="active" if source == "console" else "candidate",
                    review_reason="" if source == "console" else "robot", robot_visible=robot_visible,
                    version=1, confirmed_at=now if source == "console" else None)
    session.add(memory)
    session.flush()
    audit(session, actor="owner" if source == "console" else "robot_tool", action="memory.create",
          owner_id=owner.id, workspace_id=workspace.id, target_type="memory", target_id=memory.id,
          status=memory.status)
    return memory, True


def update_memory(session: Session, owner: Owner, memory_id, text: str, robot_visible: bool) -> Memory:
    """An owner correction: replaces the text in place (no copy of the old text is kept) and counts as review."""
    text = clean_text(text)
    memory = get_memory(session, owner, memory_id, lock=True)
    clash = session.scalar(select(Memory.id).where(*_scope(owner, personal_workspace(session, owner)),
                                                   _same_text(text), Memory.id != memory.id))
    if clash is not None:
        raise ValueError("That preference is already remembered.")
    changed = text != memory.text or robot_visible != memory.robot_visible
    if changed:
        _ledger_append("edit", memory.id, memory.version + 1)
        memory.version += 1
        memory.text, memory.robot_visible = text, robot_visible
    if memory.status != "active":
        memory.status, memory.review_reason, memory.confirmed_at = "active", "", utcnow()
    audit(session, actor="owner", action="memory.update", owner_id=owner.id, workspace_id=memory.workspace_id,
          target_type="memory", target_id=memory.id, version=memory.version, changed=changed)
    return memory


def confirm_memory(session: Session, owner: Owner, memory_id) -> Memory:
    memory = get_memory(session, owner, memory_id, lock=True)
    if memory.status != "active":
        memory.status, memory.review_reason, memory.confirmed_at = "active", "", utcnow()
        audit(session, actor="owner", action="memory.confirm", owner_id=owner.id, workspace_id=memory.workspace_id,
              target_type="memory", target_id=memory.id)
    return memory


def delete_memory(session: Session, owner: Owner, memory_id) -> None:
    memory = get_memory(session, owner, memory_id, lock=True)
    _ledger_append("delete", memory.id, memory.version)  # durable before the row goes
    audit(session, actor="owner", action="memory.delete", owner_id=owner.id, workspace_id=memory.workspace_id,
          target_type="memory", target_id=memory.id, was_status=memory.status)
    session.delete(memory)
    session.flush()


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
