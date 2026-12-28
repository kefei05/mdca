"""为 MDCA 离线页面提供仅回环的 Motor-CAD 预览服务。"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import socket
from tempfile import TemporaryDirectory
from threading import Lock, Timer
from time import monotonic
from urllib.parse import unquote
import webbrowser

from .audit_draft import compile_draft, parse_paste, read_request
from .audit_loop import AuditLoopError, MAX_REQUEST as MAX_AUDIT_REQUEST, MAX_RESPONSE as MAX_AUDIT_RESPONSE, audit_loop
from .em_compare import compare_em_request
from .em_review import EMReviewError, MAX_RESULT_BYTES, MAX_RESULT_LINES, review_em_request
from .model_sessions import ModelSession, SessionError, SessionStore
from .motorcad import MotReadError, parse_mot
from .motorcad_mapping import MappingConfirmation, preview_mapping
from .motorcad_native import ORIGIN_FIELDS, NativeCSVHashMismatch, preview_native_csv_bytes


PAGE_ROUTE = "/mdca/"
PREVIEW_ROUTE = "/api/motorcad/preview"
SESSION_ROUTE = "/api/motorcad/session"
RESULTS_ROUTE = "/api/motorcad/results"
EM_REVIEW_ROUTE = "/api/motorcad/em-review"
EM_COMPARE_ROUTE = "/api/motorcad/em-compare"
AUDIT_LOOP_ROUTE = "/api/audit-loop"
AUDIT_DRAFT_ROUTE = "/api/audit-draft"
AUDIT_ROOT = Path(__file__).resolve().parents[1] / "out" / "audit-runs"
MAX_RESULT_RESPONSE_BYTES = 16 * 1024 * 1024
_MAX_RESULT_META_HEADER = 8192
_RESULT_META_LIMITS = dict(zip(ORIGIN_FIELDS, (32, 128, 512)))
MAX_BYTES = 16 * 1024 * 1024
MAX_SESSION_REQUEST_BYTES = 64 * 1024
SOCKET_TIMEOUT = 10
CONNECTION_TIMEOUT = 55
IDLE_TIMEOUT = 15 * 60
MAX_CONNECTIONS = 4
_CLOSE_DRAIN_BYTES = 64 * 1024
_CLOSE_DRAIN_SECONDS = 0.2
PAGE = Path(__file__).resolve().parents[1] / "docs" / "MDCA-graphite-review.html"
_OFFLINE_CSP = b"connect-src 'none';"
_LOCAL_CSP = b"connect-src 'self';"
_SESSION_TOKEN = re.compile(r"[0-9a-f]{64}")
_REVISION = re.compile(r'"([1-9][0-9]{0,18})"')


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("JSON 键重复")
    return result


def _result_origin_meta(headers):
    if not headers:
        return {}
    if (len(headers) != 1 or len(headers[0]) > _MAX_RESULT_META_HEADER
            or not re.fullmatch(r"(?:[A-Za-z0-9_.!~*'()-]|%[0-9A-Fa-f]{2})+", headers[0])):
        raise ValueError("结果来源声明请求头格式无效")
    try:
        data = json.loads(unquote(headers[0], errors="strict"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise ValueError("结果来源声明无法解码") from None
    if not isinstance(data, dict) or not data.keys() <= _RESULT_META_LIMITS.keys():
        raise ValueError("结果来源声明字段无效")
    for key, value in data.items():
        if (type(value) is not str or len(value) > _RESULT_META_LIMITS[key]
                or re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", value)):
            raise ValueError("结果来源声明值无效")
    if data.get("result_origin", "unknown") not in ("unknown", "existing_solution", "export_recalculation"):
        raise ValueError("结果来源声明枚举无效")
    return data


def _interrupt(connection: socket.socket) -> None:
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class LocalServer(ThreadingHTTPServer):
    """限制同时处理的连接，退出时关闭连接并等待临时副本清理。"""

    daemon_threads = False
    allow_reuse_address = False
    timeout = 0.5

    def __init__(self, page: bytes, *, audit_root=AUDIT_ROOT):
        self.page = page
        self.sessions = SessionStore()
        self.audit_root = audit_root
        self.audit_lock = Lock()
        self._active: set[socket.socket] = set()
        self._lock = Lock()
        self._last_activity = monotonic()
        super().__init__(("127.0.0.1", 0), PreviewHandler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"

    @property
    def url(self) -> str:
        return self.origin + PAGE_ROUTE

    def process_request(self, request, client_address):
        with self._lock:
            accepted = len(self._active) < MAX_CONNECTIONS
            if accepted:
                self._active.add(request)
                self._last_activity = monotonic()
        if not accepted:
            self.close_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._finish_request(request)
            raise

    def process_request_thread(self, request, client_address):
        timer = Timer(CONNECTION_TIMEOUT, _interrupt, args=(request,))
        timer.daemon = True
        timer.start()
        try:
            super().process_request_thread(request, client_address)
        finally:
            timer.cancel()
            self._finish_request(request)

    def _finish_request(self, request):
        with self._lock:
            self._active.discard(request)
            self._last_activity = monotonic()

    def handle_error(self, request, client_address):
        # 请求行、路径和底层异常可能含有私人内容。
        pass

    def shutdown_request(self, request):
        # 拒绝请求时浏览器可能还在发送。先发送 FIN，再有限地丢弃待收字节，避免复位吞掉错误响应。
        deadline = monotonic() + _CLOSE_DRAIN_SECONDS
        remaining = _CLOSE_DRAIN_BYTES
        try:
            request.shutdown(socket.SHUT_WR)
            while remaining and (timeout := deadline - monotonic()) > 0:
                request.settimeout(timeout)
                chunk = request.recv(min(remaining, 8192))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        finally:
            self.close_request(request)

    def server_close(self):
        with self._lock:
            for connection in self._active:
                _interrupt(connection)
        try:
            super().server_close()
        finally:
            self.sessions.clear()

    def service_actions(self):
        self.sessions.expire()

    def serve_until_idle(self, idle_seconds: float = IDLE_TIMEOUT) -> None:
        while True:
            with self._lock:
                if not self._active and monotonic() - self._last_activity >= idle_seconds:
                    return
            self.handle_request()
            self.service_actions()


class PreviewHandler(BaseHTTPRequestHandler):
    """固定页面和上传接口，一连接只处理一次请求。"""

    protocol_version = "HTTP/1.0"
    server_version = "MDCA-Local"
    sys_version = ""
    timeout = SOCKET_TIMEOUT

    def log_message(self, format, *args):
        pass

    def _reply(self, status: int, media_type: str, data: bytes, *, headers=()) -> None:
        self.send_response(status)
        self.send_header("Content-Type", media_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD":
            self.wfile.write(data)

    def _error(self, status: int, code: str, *, details=None) -> None:
        result = {"error": code}
        if details is not None:
            result["details"] = details
        body = json.dumps(result).encode("utf-8")
        self._reply(status, "application/json; charset=utf-8", body)

    def send_error(self, code, message=None, explain=None):
        # 丢弃 BaseHTTPRequestHandler 生成的含请求内容的诊断。
        self._error(code, "invalid_http_request")

    def _local_request(self, *, require_origin: bool = False) -> bool:
        host = self.headers.get_all("Host", [])
        origin = self.headers.get_all("Origin", [])
        valid_origin = origin == [self.server.origin] or (not require_origin and not origin)
        if host != [self.server.host] or not valid_origin:
            self._error(HTTPStatus.FORBIDDEN, "local_origin_required")
            return False
        return True

    def do_GET(self):
        if not self._local_request():
            return
        if self.path != PAGE_ROUTE:
            self._error(HTTPStatus.NOT_FOUND, "route_not_found")
            return
        self._reply(HTTPStatus.OK, "text/html; charset=utf-8", self.server.page)

    do_HEAD = do_GET

    def do_OPTIONS(self):
        if self._local_request():
            self._error(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")

    def _request_size(self, limit: int, too_large: str) -> int | None:
        # 只接收单一 Content-Length，拒绝传输编码及客户端声明的内容编码。
        if self.headers.get_all("Transfer-Encoding") or self.headers.get_all("Content-Encoding"):
            self._error(HTTPStatus.BAD_REQUEST, "unsupported_body_encoding")
            return None
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            self._error(HTTPStatus.LENGTH_REQUIRED, "content_length_required")
            return None
        if len(lengths) != 1 or re.fullmatch(r"[0-9]+", lengths[0]) is None:
            self._error(HTTPStatus.BAD_REQUEST, "invalid_content_length")
            return None
        digits = lengths[0].lstrip("0") or "0"
        if len(digits) > len(str(limit)) or int(digits) > limit:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, too_large)
            return None
        return int(digits)

    def do_POST(self):
        if not self._local_request(require_origin=True):
            return
        if self.path not in (PREVIEW_ROUTE, SESSION_ROUTE, RESULTS_ROUTE, EM_REVIEW_ROUTE,
                             EM_COMPARE_ROUTE, AUDIT_LOOP_ROUTE, AUDIT_DRAFT_ROUTE):
            self._error(HTTPStatus.NOT_FOUND, "route_not_found")
            return
        if self.headers.get_all("X-MDCA-Request", []) != ["preview-v1"]:
            self._error(HTTPStatus.FORBIDDEN, "preview_header_required")
            return
        try:
            if self.path == PREVIEW_ROUTE:
                self._upload_preview()
            elif self.path == RESULTS_ROUTE:
                self._upload_results()
            elif self.path == EM_REVIEW_ROUTE:
                self._em_action(review_em_request, "invalid_em_review_request", "em_review_failed")
            elif self.path == EM_COMPARE_ROUTE:
                self._em_action(compare_em_request, "invalid_em_compare_request", "em_compare_failed")
            elif self.path == AUDIT_LOOP_ROUTE:
                self._audit_action()
            elif self.path == AUDIT_DRAFT_ROUTE:
                self._draft_action()
            else:
                self._session_action()
        except SessionError as error:
            self._error(error.status, error.code)

    def _read_body(self, media_type: str, limit: int, wrong_type: str, too_large: str) -> bytes | None:
        types = self.headers.get_all("Content-Type", [])
        allowed = (media_type, media_type + "; charset=utf-8") if media_type == "application/json" else (media_type,)
        if len(types) != 1 or types[0].lower() not in allowed:
            self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, wrong_type)
            return None
        size = self._request_size(limit, too_large)
        if size is None:
            return None
        try:
            data = self.rfile.read(size)
        except (TimeoutError, socket.timeout):
            self._error(HTTPStatus.REQUEST_TIMEOUT, "upload_timeout")
            return None
        if len(data) != size:
            self._error(HTTPStatus.BAD_REQUEST, "incomplete_upload")
            return None
        return data

    def _upload_results(self):
        result_types = self.headers.get_all("X-MDCA-Result-Type", [])
        if len(result_types) != 1 or result_types[0] not in ("SteadyState", "EMagnetic"):
            self._error(HTTPStatus.BAD_REQUEST, "invalid_result_type")
            return
        hashes = self.headers.get_all("X-MDCA-SHA256", [])
        if len(hashes) != 1 or re.fullmatch(r"[0-9a-f]{64}", hashes[0]) is None:
            self._error(HTTPStatus.BAD_REQUEST, "invalid_result_sha256")
            return
        try:
            origin = _result_origin_meta(self.headers.get_all("X-MDCA-Origin-Meta", []))
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "invalid_result_origin_meta")
            return
        data = self._read_body("application/octet-stream", MAX_RESULT_BYTES,
                               "invalid_result_media_type", "result_upload_too_large")
        if data is None:
            return
        # CRLF 只计一行，未以换行收尾的部分也要计入。
        line_count = data.count(b"\n") + data.count(b"\r") - data.count(b"\r\n")
        if data and not data.endswith((b"\n", b"\r")):
            line_count += 1
        if line_count > MAX_RESULT_LINES:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "result_line_limit_exceeded")
            return
        try:
            preview = preview_native_csv_bytes(data, expected_sha256=hashes[0],
                                               result_type=result_types[0], **origin)
        except NativeCSVHashMismatch:
            self._error(HTTPStatus.UNPROCESSABLE_ENTITY, "result_hash_mismatch")
            return
        except ValueError:
            self._error(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_result_csv")
            return
        # 重复分区名和单元格可能使 JSON 远大于上传字节，分段编码后再决定响应。
        body = bytearray()
        encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
        for part in encoder.iterencode(preview):
            encoded = part.encode("utf-8")
            if len(body) + len(encoded) > MAX_RESULT_RESPONSE_BYTES:
                self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "result_response_too_large")
                return
            body.extend(encoded)
        self._reply(HTTPStatus.OK, "application/json; charset=utf-8", body)

    def _em_action(self, operation, invalid_request, failure):
        data = self._read_body("application/json", MAX_AUDIT_REQUEST, "json_required", "result_upload_too_large")
        if data is None:
            return
        try:
            request = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
            with self.server.audit_lock:
                result = operation(request)
            body = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        except EMReviewError as error:
            self._error(error.status, error.code)
            return
        except (ValueError, RecursionError):
            self._error(HTTPStatus.BAD_REQUEST, invalid_request)
            return
        if len(body) > MAX_RESULT_RESPONSE_BYTES:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "result_response_too_large")
            return
        self._reply(HTTPStatus.OK, "application/json; charset=utf-8", body)

    def _draft_action(self):
        data = self._read_body("application/json", MAX_AUDIT_REQUEST, "json_required", "audit_request_too_large")
        if data is None:
            return
        try:
            request = read_request(data)
            if "model_sha256" in request:
                token = self._session_token()
                revision = self._revision(required=True)
                if request["action"] == "run":
                    # 锁顺序固定为 audit_lock、会话锁。
                    snapshot = self.server.sessions.current_for_audit(token, revision)
                else:
                    snapshot = nullcontext(self.server.sessions.get(token, revision))
            else:
                if self.headers.get_all("X-MDCA-Session") or self.headers.get_all("If-Match"):
                    raise AuditLoopError(HTTPStatus.BAD_REQUEST, "unexpected_model_binding")
                snapshot = nullcontext()
            if request["action"] == "paste":
                result = parse_paste(request["text"])
            elif request["action"] == "preview":
                with snapshot as session:
                    result = compile_draft(request, session)
            else:
                with self.server.audit_lock, snapshot as session:
                    draft = compile_draft(request, session)
                    if not draft["ready"]:
                        raise AuditLoopError(HTTPStatus.CONFLICT, "draft_not_ready")
                    if draft["sha256"] != request["sha256"]:
                        raise AuditLoopError(HTTPStatus.CONFLICT, "draft_hash_mismatch")
                    formal = {key: request[key] for key in ("design_id", "version", "point_id")}
                    formal.update(action="run", confirmed=True,
                                  cases=[{"text": draft["text"], "sha256": draft["sha256"]}])
                    result = audit_loop(self.server.audit_root, json.dumps(formal).encode("utf-8"))
            body = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
            if len(body) > MAX_AUDIT_RESPONSE:
                self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "audit_response_too_large")
                return
        except SessionError:
            raise
        except AuditLoopError as error:
            self._error(error.status, error.code)
            return
        except Exception:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "audit_draft_failed")
            return
        self._reply(HTTPStatus.OK, "application/json; charset=utf-8", body)

    def _audit_action(self):
        data = self._read_body("application/json", MAX_AUDIT_REQUEST, "json_required", "audit_request_too_large")
        if data is None:
            return
        try:
            with self.server.audit_lock:
                result = audit_loop(self.server.audit_root, data)
            body = bytearray()
            encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            for part in encoder.iterencode(result):
                encoded = part.encode("utf-8")
                if len(body) + len(encoded) > MAX_AUDIT_RESPONSE:
                    self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "audit_response_too_large")
                    return
                body.extend(encoded)
        except AuditLoopError as error:
            self._error(error.status, error.code, details=error.details)
            return
        except Exception:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "audit_archive_failed")
            return
        self._reply(HTTPStatus.OK, "application/json; charset=utf-8", body)

    def _session_token(self, *, upload: bool = False) -> str | None:
        headers = self.headers.get_all("X-MDCA-Session", [])
        if not headers and upload:
            return None
        if len(headers) == 1 and (_SESSION_TOKEN.fullmatch(headers[0]) or (upload and headers[0] == "create")):
            return headers[0]
        raise SessionError(HTTPStatus.BAD_REQUEST, "invalid_session_header")

    def _revision(self, *, required: bool) -> int | None:
        headers = self.headers.get_all("If-Match", [])
        if not headers:
            if required:
                raise SessionError(HTTPStatus.PRECONDITION_REQUIRED, "revision_required")
            return None
        match = _REVISION.fullmatch(headers[0]) if len(headers) == 1 else None
        if match is None:
            raise SessionError(HTTPStatus.BAD_REQUEST, "invalid_revision")
        return int(match[1])

    def _upload_preview(self):
        token = self._session_token(upload=True)
        replacing = token not in (None, "create")
        revision = self._revision(required=replacing)
        if replacing:
            self.server.sessions.get(token, revision)
        elif revision is not None:
            raise SessionError(HTTPStatus.BAD_REQUEST, "unexpected_revision")
        data = self._read_body("application/octet-stream", MAX_BYTES, "binary_file_required", "file_too_large")
        if data is None:
            return
        if not data:
            self._error(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_model")
            return
        try:
            with TemporaryDirectory(prefix="mdca-preview-") as directory:
                snapshot = Path(directory) / "upload.mot"
                snapshot.write_bytes(data)
                document = parse_mot(snapshot)
                preview = preview_mapping(document)
                # 无分区或无可展示候选的文本无法作为此页面的模型导入。
                if not document.sections or not any(target.candidates for target in preview.targets):
                    payload = None
                else:
                    payload = preview.to_json().encode("utf-8")
        except MotReadError as error:
            if error.code == "unsupported_encoding":
                self._error(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_model")
            else:
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "preview_failed")
            return
        except Exception:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "preview_failed")
            return

        if payload is None:
            self._error(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_model")
            return
        headers = ()
        if token == "create":
            token, session = self.server.sessions.create(document, preview)
            headers = self._session_headers(token, session)
        elif replacing:
            session = self.server.sessions.replace_model(token, revision, document, preview)
            headers = self._session_headers(token, session)
        self._reply(HTTPStatus.OK, "application/json; charset=utf-8", payload, headers=headers)

    @staticmethod
    def _session_headers(token: str, session: ModelSession):
        return (("X-MDCA-Session", token), ("ETag", f'"{session.revision}"'))

    def _session_action(self):
        token = self._session_token()
        data = self._read_body("application/json", MAX_SESSION_REQUEST_BYTES, "json_required", "request_too_large")
        if data is None:
            return
        try:
            request = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
            # 逐案内存只接收可安全往返 JSON 的值，拒绝非有限数和孤立代理字符。
            json.dumps(request, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except (ValueError, RecursionError):
            raise SessionError(HTTPStatus.BAD_REQUEST, "invalid_json") from None
        action = request.get("action") if isinstance(request, dict) else None
        if not isinstance(action, str) or action not in ("state", "confirm", "revoke", "revalidate", "close"):
            raise SessionError(HTTPStatus.BAD_REQUEST, "invalid_session_action")
        attempts = self.headers.get_all("X-MDCA-Confirm-Attempt", [])
        if attempts and (action != "confirm" or len(attempts) != 1 or re.fullmatch(r"[0-9a-f]{32}", attempts[0]) is None):
            raise SessionError(HTTPStatus.BAD_REQUEST, "invalid_confirmation_attempt")
        accepted = {"action"}
        if action == "confirm":
            accepted.add("confirmation")
        if action == "revoke":
            accepted.add("confirmation_id")
        if request.keys() != accepted:
            raise SessionError(HTTPStatus.BAD_REQUEST, "invalid_session_payload")
        revision = self._revision(required=action != "state")
        store = self.server.sessions
        duplicate = False
        try:
            if action == "confirm":
                fields = request["confirmation"]
                try:
                    claim = MappingConfirmation(**fields)
                except TypeError:
                    raise SessionError(HTTPStatus.BAD_REQUEST, "invalid_confirmation_payload") from None
                session, duplicate = store.confirm_with_outcome(token, revision, claim)
            elif action == "revoke":
                confirmation_id = request["confirmation_id"]
                if type(confirmation_id) is not int or confirmation_id < 1:
                    raise SessionError(HTTPStatus.BAD_REQUEST, "invalid_confirmation_id")
                session = store.revoke(token, revision, confirmation_id)
            elif action == "revalidate":
                session = store.revalidate(token, revision)
            elif action == "close":
                store.close(token, revision)
                self._reply(HTTPStatus.OK, "application/json; charset=utf-8", b'{"closed":true}')
                return
            else:
                session = store.get(token, revision)
        except SessionError:
            raise
        except Exception:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "preview_failed")
            return

        proof_ids = [{"confirmation_id": entry.identity, "confirmation_index": index}
                     for index, entry in enumerate(session.confirmations, 1)]
        # MappingPreview 保持原字段。返回服务器标识与序号，原始声明和证据文本不回传。
        payload = json.dumps({"revision": session.revision, "confirmations": proof_ids,
                              "preview": asdict(session.preview)}, ensure_ascii=False, allow_nan=False).encode("utf-8")
        headers = self._session_headers(token, session)
        if duplicate and attempts:
            headers += (("X-MDCA-Duplicate-Attempt", attempts[0]),)
        self._reply(HTTPStatus.OK, "application/json; charset=utf-8", payload, headers=headers)


def create_server(*, audit_root=AUDIT_ROOT) -> LocalServer:
    """只改响应中的 CSP 文本，磁盘 HTML 保持原样。"""
    page = PAGE.read_bytes()
    if page.count(_OFFLINE_CSP) != 1:
        raise ValueError("离线页面的 CSP 标记不符合预期")
    return LocalServer(page.replace(_OFFLINE_CSP, _LOCAL_CSP, 1), audit_root=audit_root)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true", help="仅启动本地服务，用于自动化验证")
    args = parser.parse_args(argv)
    try:
        server = create_server()
    except (OSError, ValueError):
        print("MDCA 本地服务无法启动。请核对离线页面与回环网络。", flush=True)
        return 1
    try:
        with server:
            print(f"MDCA: {server.url}", flush=True)
            print("按 Ctrl+C 或关闭此窗口停止服务。空闲 15 分钟自动停止。", flush=True)
            if not args.no_browser:
                try:
                    opened = webbrowser.open(server.url, new=2)
                except (OSError, webbrowser.Error):
                    opened = False
                if not opened:
                    print("无法自动打开浏览器，请在浏览器中访问上述地址。", flush=True)
            server.serve_until_idle()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
