"""本地模型会话。保存解析快照和人工声明，映射状态由现有内核计算。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from http import HTTPStatus
import json
from secrets import token_hex
from threading import Lock
from time import monotonic

from .motorcad import MotDocument
from .motorcad_mapping import MappingConfirmation, MappingPreview, preview_mapping


SESSION_IDLE_SECONDS = 15 * 60
MAX_SESSIONS = 8
MAX_SESSION_INPUT_BYTES = 32 * 1024 * 1024
MAX_CONFIRMATIONS = 128


class SessionError(Exception):
    """仅携带可返回给调用方的固定错误码。"""

    def __init__(self, status: HTTPStatus, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class SessionConfirmation:
    identity: int
    claim: MappingConfirmation
    digest: bytes


@dataclass(frozen=True)
class ModelSession:
    revision: int
    document: MotDocument
    preview: MappingPreview
    confirmations: tuple[SessionConfirmation, ...] = ()
    next_id: int = 1


class SessionStore:
    """按随机访问令牌隔离会话，用版本条件提交重新计算的结果。"""

    def __init__(self):
        self._sessions: dict[str, tuple[ModelSession, float]] = {}
        self._lock = Lock()

    def _expire(self, now: float) -> None:
        for token in [key for key, (_, deadline) in self._sessions.items() if deadline <= now]:
            del self._sessions[token]

    def expire(self) -> None:
        with self._lock:
            self._expire(monotonic())

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()

    def _current(self, token: str, revision: int | None) -> ModelSession:
        self._expire(monotonic())
        entry = self._sessions.get(token)
        if entry is None:
            raise SessionError(HTTPStatus.NOT_FOUND, "session_not_found")
        session, _ = entry
        if revision is not None and session.revision != revision:
            raise SessionError(HTTPStatus.PRECONDITION_FAILED, "stale_revision")
        return session

    def _put(self, token: str, session: ModelSession) -> None:
        self._sessions[token] = session, monotonic() + SESSION_IDLE_SECONDS

    def _check_capacity(self, token: str, size: int) -> None:
        total = size + sum(session.document.size_bytes for key, (session, _) in self._sessions.items() if key != token)
        if total > MAX_SESSION_INPUT_BYTES:
            raise SessionError(HTTPStatus.SERVICE_UNAVAILABLE, "session_capacity_reached")

    def create(self, document: MotDocument, preview: MappingPreview) -> tuple[str, ModelSession]:
        session = ModelSession(1, document, preview)
        with self._lock:
            self._expire(monotonic())
            if len(self._sessions) >= MAX_SESSIONS:
                raise SessionError(HTTPStatus.SERVICE_UNAVAILABLE, "session_capacity_reached")
            token = token_hex(32)
            while token in self._sessions:
                token = token_hex(32)
            self._check_capacity(token, document.size_bytes)
            self._put(token, session)
        return token, session

    def get(self, token: str, revision: int | None = None) -> ModelSession:
        with self._lock:
            session = self._current(token, revision)
            self._put(token, session)
            return session

    @contextmanager
    def current_for_audit(self, token: str, revision: int):
        """归档期间保留当前修订，确认、撤销及替换按同一把锁排序。"""
        with self._lock:
            session = self._current(token, revision)
            self._put(token, session)
            yield session

    def replace_model(self, token: str, revision: int, document: MotDocument, preview: MappingPreview) -> ModelSession:
        with self._lock:
            current = self._current(token, revision)
            self._check_capacity(token, document.size_bytes)
            session = ModelSession(revision + 1, document, preview, next_id=current.next_id)
            self._put(token, session)
            return session

    def _recalculate(self, token: str, session: ModelSession, confirmations: tuple[SessionConfirmation, ...],
                     next_id: int) -> ModelSession:
        # 计算不占用全局锁。提交时再次核对版本，避免较慢的结果覆盖新模型或撤销操作。
        preview = preview_mapping(session.document, (entry.claim for entry in confirmations))
        updated = replace(session, revision=session.revision + 1, preview=preview,
                          confirmations=confirmations, next_id=next_id)
        with self._lock:
            self._current(token, session.revision)
            self._put(token, updated)
        return updated

    def confirm(self, token: str, revision: int, claim: MappingConfirmation) -> ModelSession:
        session, _ = self.confirm_with_outcome(token, revision, claim)
        return session

    def confirm_with_outcome(self, token: str, revision: int, claim: MappingConfirmation) -> tuple[ModelSession, bool]:
        """返回会话和本次声明是否完全重复。"""
        session = self.get(token, revision)
        if (claim.file_sha256 != session.document.file_sha256 or type(claim.mapping_version) is not int
                or claim.mapping_version != session.preview.mapping_version):
            raise SessionError(HTTPStatus.CONFLICT, "stale_confirmation")
        # JSON 摘要区分整数与布尔值，避免 Python 相等比较掩盖非法声明。
        canonical = json.dumps(asdict(claim), sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
        digest = sha256(canonical).digest()
        if any(digest == existing.digest for existing in session.confirmations):
            return self.get(token, revision), True
        if len(session.confirmations) >= MAX_CONFIRMATIONS:
            raise SessionError(HTTPStatus.CONFLICT, "confirmation_capacity_reached")
        entry = SessionConfirmation(session.next_id, claim, digest)
        return self._recalculate(token, session, (*session.confirmations, entry), session.next_id + 1), False

    def revoke(self, token: str, revision: int, confirmation_id: int) -> ModelSession:
        session = self.get(token, revision)
        claims = tuple(entry for entry in session.confirmations if entry.identity != confirmation_id)
        if len(claims) == len(session.confirmations):
            raise SessionError(HTTPStatus.NOT_FOUND, "confirmation_not_found")
        return self._recalculate(token, session, claims, session.next_id)

    def revalidate(self, token: str, revision: int) -> ModelSession:
        session = self.get(token, revision)
        return self._recalculate(token, session, session.confirmations, session.next_id)

    def close(self, token: str, revision: int) -> None:
        with self._lock:
            self._current(token, revision)
            del self._sessions[token]
