"""The local HTTP interface of `pros review`: standard library only, bound to 127.0.0.1.

Exposure and request rules:
- The listening address is the constant HOST; there is no option to bind anything else.
- Every request must carry `Host: 127.0.0.1:<port>`, so a DNS-rebinding page cannot reach it.
- Everything is served under a random per-launch path (`base`); anything else gets one fixed 404.
  The session cookie's Path is that directory, because browsers send cookies to every port of
  127.0.0.1: another local page is never asked for this path, so it is never sent the cookie. No
  redirect names the host, and none is sent to a request outside the path.
- Every page needs the session cookie, set by opening a sign-in URL. Each sign-in URL works once
  and redirects to an address without it, so browser history keeps nothing usable: the printed
  link (`<base>/?token=`), and tickets (`<base>/?ticket=`, short-lived) which browser-launch.ps1
  asks for with a key it got once for the printed link. The link token, key, tickets, cookie and
  form token are separate random values, compared in constant time.
- Every POST also needs the form token as a field, a same-origin `Origin` (when the browser sends
  one; `null` only with `Sec-Fetch-Site: same-origin`), a urlencoded body under MAX_BODY_BYTES
  and each field at most once. The cookie is `SameSite=Strict` and `HttpOnly`.
- Responses forbid scripts, framing, caching and referrers. Errors show fixed codes, never a
  traceback, path content or a secret.
- Scheduling is off unless the server is given a `scheduler` (a provider factory). Only the CLI
  builds one, after both start gates; no GET, page render or other action calls it. The schedule
  action is a POST like the others, under every rule above, and answers with a redirect, so a
  browser refresh repeats the GET, never the request.
- Each connection has its own thread, an idle limit and a total limit, and connections are capped.
  Everything is read and checked before the lock is taken, so only a signed-in request ever waits
  for or holds it, and nothing is read from or written to a socket under it. Pages and actions
  run one at a time; signing in and the launcher's calls need no lock, so a busy page answers them.
  Over the cap, a few short connections are kept for the launcher's calls alone, the newest first.
- Stopping refuses every action that has not started and waits for the one that has, however long
  it takes, then (briefly) until its answer is sent; a second Ctrl+C gives up waiting.
- Files that cannot be read just now are a temporary error on the draft that was asked for. Such
  a page never says that nothing was changed: it keeps the action's own error, and says what this
  page recorded for the draft until the draft could be shown again.
- The cookie name carries the port, so two pages keep their own sessions. On Windows the port is
  never shared with another page (no address reuse).

This is a barrier against other sites, other ports and accidents. It is not authentication: any
local process that can read the terminal or the owner's files can act as the owner.
"""

import hmac
import io
import re
import secrets
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from shipyap.editorial.errors import EditorialError
from shipyap.publication.approval import Candidate, confirmation_phrase
from shipyap.publication.errors import PublicationError, PublicationErrorCode
from shipyap.publication.history import fingerprint
from shipyap.publication.ledger import ReviewSubject
from shipyap.publication.port import SchedulingProvider
from shipyap.review.pages import (
    STOP_MESSAGE,
    ApprovalDefaults,
    DemoExample,
    Page,
    StoryView,
    message_page,
    queue_page,
    story_page,
)
from shipyap.review.service import (
    ReviewDesk,
    ReviewError,
    ReviewErrorCode,
    ReviewState,
    parse_rating,
    x_digest,
)
from shipyap.review.x_post import XPost
from shipyap.stories.errors import StoryError

HOST = "127.0.0.1"
COOKIE = "pros_review"  # + "_<port>"
IDLE_SECONDS = 10
REQUEST_SECONDS = 20  # one whole request, however slowly it is sent
MAX_CONNECTIONS = 32
RESERVED = 4  # more connections, for the launcher's calls only; the oldest makes room
RESERVED_LIMIT = 20  # with those told to leave, which takes them up to POLL_SECONDS
POLL_SECONDS = 0.1
RESERVE_SECONDS = 1.5  # one whole request there; the link handler waits 3 s
REPLY_SECONDS = IDLE_SECONDS + 2  # stopping: for answers being sent (each has IDLE_SECONDS)
RETRY_SECONDS = 2
TICKET_SECONDS = 120
MAX_TICKETS = 16
CLOSE_NOTE_SECONDS = 1
PAGE_HEADER = "X-Shipyap-Page"  # the launcher's calls: which page answered (the cookie name)
MAX_BODY_BYTES = 256 * 1024
MAX_FIELDS = 200
_HEADERS = (
    (
        "Content-Security-Policy",
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'",
    ),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Cache-Control", "no-store"),
)
_LENGTH = re.compile(r"0|[1-9][0-9]{0,17}")
_GONE = frozenset({ReviewErrorCode.STORY_NOT_FOUND, ReviewErrorCode.NOT_REVIEWABLE})
_Failure = (ReviewError, PublicationError, EditorialError, StoryError)
_HALTED_BY_STOP = frozenset(
    {"sheet", "repost-sheet", "approve", "schedule"}
)  # edit and reject send nothing


@dataclass
class Confirmation:
    key: str
    subject: ReviewSubject
    seq: int
    candidate: Candidate
    x_post: XPost
    completed_seq: int | None = None
    warning: tuple[str, ...] = ()
    repost_history: str | None = None


class ReviewServer(ThreadingHTTPServer):
    # Windows: SO_REUSEADDR would let a second page bind a port that is in use, and the first
    # page would keep answering. Elsewhere it only frees a port in TIME_WAIT.
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True  # an idle connection never keeps a stopped page alive

    def __init__(
        self,
        desk: ReviewDesk,
        port: int,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        scheduler: Callable[[], SchedulingProvider] | None = None,
        defaults: Callable[[], ApprovalDefaults | None] | None = None,
        stopped: Callable[[], bool] = lambda: False,
        demo_example: DemoExample | None = None,
        waiting: Callable[[], None] = lambda: None,
    ) -> None:
        if desk.demo_mode and scheduler is not None:
            raise ValueError("a demo cannot have a scheduler")
        self.desk = desk
        self.demo_example = demo_example
        self.defaults = defaults  # pre-fills the approval form; None: empty fields
        self.base = f"/{secrets.token_urlsafe(32)}"
        self.token = secrets.token_urlsafe(32)  # the form field
        self.session = secrets.token_urlsafe(32)  # the cookie
        self._link: str | None = secrets.token_urlsafe(32)  # the printed URL; None once used
        self._key: str | None = None  # the launcher's, once given out
        self._tickets: dict[str, float] = {}  # ticket -> when it expires
        self._grants = threading.Lock()  # the three above; held for a moment, never for I/O
        self.confirmations: dict[str, Confirmation] = {}
        self.recorded: dict[str, str] = {}  # story -> what was recorded and not shown yet
        self.clock = clock
        self.scheduler = scheduler  # None: scheduling is off (the default)
        # The owner's STOP file, asked on every request: while it exists nothing is approved or
        # sent to Buffer, and nothing already in Buffer is cancelled.
        self.stopped = stopped
        self.waiting = waiting  # told once, when stopping has to wait for an action
        self.lock = threading.Lock()  # pages and actions run one at a time
        self.closing = threading.Event()
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._reserve = threading.Lock()  # the two below; held for a moment, never for I/O
        self._reserved: dict[object, bool] = {}  # connection -> told to leave
        self._replies = threading.Condition()
        self.replying: set[object] = set()  # connections whose action's answer is not sent yet
        self._closed = False
        self._ended = False  # nothing runs any more, and nothing can start (the lock is kept)
        self.abandoned = False  # stopped by a second Ctrl+C, with an action still running
        super().__init__((HOST, port), _Handler)
        self.start_url = f"{self.origin}{self.base}/?token={self._link}"

    def server_bind(self) -> None:
        # HTTPServer.server_bind would look the host name up (getfqdn); nothing here needs it.
        super(HTTPServer, self).server_bind()
        self.server_name, self.server_port = HOST, self.server_address[1]

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            if not self._admit_reserved(request):
                self.shutdown_request(request)
                return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._leave(request)  # the thread did not start
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.reply_sent(request)
            self._leave(request)

    def _admit_reserved(self, request) -> bool:
        """Every ordinary connection is taken. Idle ones must not keep the launcher out, so the
        newest connection gets in and the oldest reserved one is told to leave for it."""
        with self._reserve:
            if len(self._reserved) >= RESERVED_LIMIT:
                return False
            staying = [r for r, leaving in self._reserved.items() if not leaving]
            if len(staying) >= RESERVED:
                self._reserved[staying[0]] = True
            self._reserved[request] = False
            return True

    def told_to_leave(self, request) -> bool:
        with self._reserve:
            return self._reserved.get(request, False)

    def is_reserved(self, request) -> bool:
        with self._reserve:
            return request in self._reserved

    def _leave(self, request) -> None:
        with self._reserve:
            reserved = self._reserved.pop(request, None) is not None
        if not reserved:
            self._slots.release()

    def reply_started(self, request) -> None:
        with self._replies:
            self.replying.add(request)

    def reply_sent(self, request) -> None:
        with self._replies:
            self.replying.discard(request)
            self._replies.notify_all()

    def wait_for_replies(self) -> None:
        """Until every answer is sent, or REPLY_SECONDS: the action itself has ended."""
        end = time.monotonic() + REPLY_SECONDS
        with self._replies:
            while self.replying and time.monotonic() < end:
                self._replies.wait(0.25)

    def server_close(self) -> None:
        """Refuse every action that has not started, then wait for the one that has (it may be
        recording or sending), without a limit: a Buffer request has no fixed worst case. The
        lock is kept, so nothing starts afterwards. Ctrl+C at any moment raises out of here."""
        try:
            self.closing.set()
            super().server_close()
            if self._closed:
                return
            self._closed = True
            if not self.lock.acquire(timeout=CLOSE_NOTE_SECONDS):
                try:
                    self.waiting()
                except OSError:
                    pass  # no console any more; the wait matters more than the note
                # In slices: on Windows an untimed acquire cannot be interrupted by Ctrl+C.
                while not self.lock.acquire(timeout=0.25):
                    pass
            self._ended = True
            self.wait_for_replies()
        except KeyboardInterrupt:
            # An idle page has nothing to warn about: the lock is free, or kept since the end.
            self._ended = self._ended or self.lock.acquire(blocking=False)
            self.abandoned = not self._ended
            raise

    def handle_error(self, request, client_address) -> None:
        pass  # a dropped connection; nothing is logged

    @property
    def cookie(self) -> str:
        return f"{COOKIE}_{self.server_port}"

    @property
    def origin(self) -> str:
        return f"http://{HOST}:{self.server_port}"

    # --- signing in ------------------------------------------------------------------------

    def claim(self, fields: dict[str, list[str]]) -> bool:
        """Use up a sign-in URL: the printed link or a ticket, each once."""
        given = {name: fields[name] for name in ("token", "ticket") if name in fields}
        if len(given) != 1:
            return False
        ((name, values),) = given.items()
        if len(values) != 1:
            return False
        with self._grants:
            if name == "token":
                if self._link is None or not _equal(values[0], self._link):
                    return False
                self._link = None  # it is in browser history now: no page and no key for it
                return True
            found = [t for t in self._tickets if _equal(values[0], t)]
            return any(self._tickets.pop(t) > time.monotonic() for t in found)

    def exchange(self, link: str) -> str | None:
        """The launcher's key for the printed link, given out once and only before the link is
        used. The link itself still opens the page once."""
        with self._grants:
            if self._link is None or self._key is not None or not _equal(link, self._link):
                return None
            self._key = secrets.token_urlsafe(32)
            return self._key

    def ticket(self, key: str) -> str | None:
        """A one-use, short-lived sign-in ticket for whoever has the launcher's key."""
        with self._grants:
            if self._key is None or not _equal(key, self._key):
                return None
            now = time.monotonic()
            # Oldest first, as they were added: many can share one tick of the clock.
            live = [(t, end) for t, end in self._tickets.items() if end > now]
            self._tickets = dict(live[-(MAX_TICKETS - 1) :])
            ticket = secrets.token_urlsafe(32)
            self._tickets[ticket] = now + TICKET_SECONDS
            return ticket


class _Timed(io.RawIOBase):
    """A socket's bytes, under the idle limit per read and one deadline for the whole request."""

    def __init__(self, sock, seconds: float, leave: Callable[[], bool] | None = None) -> None:
        self.sock = sock
        self.deadline = time.monotonic() + seconds
        self.leave = leave  # a reserved connection: asked every POLL_SECONDS (on Windows another
        # thread cannot end a wait for data by shutting the socket down)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        while True:
            left = self.deadline - time.monotonic()
            if left <= 0 or (self.leave is not None and self.leave()):
                raise TimeoutError
            self.sock.settimeout(min(IDLE_SECONDS if self.leave is None else POLL_SECONDS, left))
            try:
                return self.sock.recv_into(buffer)
            except TimeoutError:
                if self.leave is None:
                    raise


class _Handler(BaseHTTPRequestHandler):
    server: ReviewServer
    server_version = "pros-review"
    sys_version = ""
    timeout = IDLE_SECONDS
    sid = ""  # the story asked for

    def setup(self) -> None:
        self.connection = self.request
        self.reserved = self.server.is_reserved(self.request)
        if self.reserved:
            leave = lambda: self.server.told_to_leave(self.request)  # noqa: E731
            reader = _Timed(self.connection, RESERVE_SECONDS, leave)
        else:
            reader = _Timed(self.connection, REQUEST_SECONDS)
        self.rfile = io.BufferedReader(reader)
        self.wfile = io.BytesIO()  # sent by finish(), after the lock is released

    def finish(self) -> None:
        try:
            self.connection.settimeout(IDLE_SECONDS)  # sendall: the limit is for all of it
            self.connection.sendall(self.wfile.getvalue())
        except OSError:
            pass  # the reader left or is too slow
        finally:
            self.rfile.close()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 (stdlib signature)
        pass  # request lines carry the path and sign-in values; nothing is logged

    # --- dispatch --------------------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 (stdlib name)
        self._guarded(self._get)

    def do_POST(self) -> None:  # noqa: N802 (stdlib name)
        self._guarded(self._post)

    def _guarded(self, admit: Callable[[], Callable[[], None] | None]) -> None:
        """`admit` reads and checks the request without the lock; what it returns runs under it.
        An unexpected defect answers with a fixed page, never a traceback or a dropped
        connection. Nothing was recorded unless the ledger committed before the defect."""
        try:
            action = admit()
            if action is None:
                return
            with self.server.lock:
                self.server.reply_started(self.request)  # until this connection is closed
                if self.server.closing.is_set():
                    page = self._message(503, "Stopping", "The page is stopping.")
                    self._render(page, retry=False)  # it will not be back at this address
                else:
                    action()
        except Exception:
            self.close_connection = True
            self.wfile, self._headers_buffer = io.BytesIO(), []
            recorded = self.server.recorded.get(self.sid, "")
            text = f"The request failed. {recorded}".strip()
            self._render(self._message(500, "Internal error", text))

    def _busy(self) -> None:
        self.close_connection = True
        text = "Too many connections are open. Close other tabs of this page and try again."
        self._render(self._message(503, "Busy", text))

    def _get(self) -> Callable[[], None] | None:
        if self.reserved:
            self._busy()
            return None
        path = self._admitted_path()
        if path is None:
            return None
        query = urlsplit(self.path).query
        if path == "/" and query:
            self._start_session(query)
            return None
        if not self._session_ok():
            return None
        parts = path.strip("/").split("/")
        notice = GONE_NOTICE if _gone_notice(query) else ""
        if path in ("/", "/queue"):
            return lambda: self._render(self._queue(notice))
        if len(parts) == 2 and parts[0] == "story":
            self.sid = parts[1]
            panel = parse_qs(query, max_num_fields=4).get("panel", [""])[0]
            focus = panel if panel in {"edit", "approve", "reject", "schedule", "decision"} else ""
            view = StoryView(focus=focus, notice=notice or None)
            return lambda: self._render(self._story(parts[1], view))
        if len(parts) == 2 and parts[0] == "open":
            return lambda: self._see_other(self._linked(parts[1]))
        self._render(self._message(404, "Not found", "There is no such page."))
        return None

    def _post(self) -> Callable[[], None] | None:
        body = self._body()  # read first: closing a socket with unread data can lose the answer
        if body is None:
            return None
        path = self._admitted_path()
        if path is None:
            return None
        if path in ("/key", "/ticket"):
            self._launcher(path, body)
            return None
        if self.reserved:
            self._busy()
            return None
        if not self._session_ok() or not self._same_origin():
            return None
        form = self._form(body)
        if form is None or not self._token_ok(form):
            return None
        return lambda: self._action(path, form)

    def _launcher(self, path: str, body: bytes) -> None:
        """browser-launch.ps1 and the link handler, never a browser: no page can ask for these.
        Answered without the lock, so this is also how a busy page shows that it is alive."""
        if self.headers.get("Origin") is not None or self.headers.get("Sec-Fetch-Site") is not None:
            self._render(self._message(403, "Refused", "Cross-site requests are refused."))
            return
        form = self._form(body)
        if form is None:
            return
        grant = self.server.exchange if path == "/key" else self.server.ticket
        value = grant(form.get("secret", "")) if not self.server.closing.is_set() else None
        if value is None:
            self._render(self._message(403, "Not signed in", "This address is not valid."))
            return
        data = value.encode("ascii")
        self.send_response(HTTPStatus.OK)
        self.send_header(PAGE_HEADER, self.server.cookie)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self._finish_headers(len(data))
        self.wfile.write(data)

    def _action(self, path: str, form: dict[str, str]) -> None:
        parts = path.strip("/").split("/")
        if len(parts) != 3 or parts[0] != "story":
            self._render(self._message(404, "Not found", "There is no such action."))
            return
        sid, action = parts[1], parts[2]
        self.sid = sid
        handler = {
            "edit": self._edit,
            "sheet": self._sheet,
            "repost-sheet": self._repost_sheet,
            "approve": self._approve,
            "cancel": self._cancel,
            "reject": self._reject,
            "schedule": self._schedule,
        }.get(action)
        if handler is None:
            self._render(self._message(404, "Not found", "There is no such action."))
            return
        if action == "schedule" and self.server.desk.demo_mode:
            self._render(
                self._message(
                    403,
                    "Scheduling disabled",
                    "This is a synthetic demo. Scheduling is permanently disabled.",
                )
            )
            return
        if action in _HALTED_BY_STOP and self.server.stopped():
            self._render(self._message(423, "STOPPED", STOP_MESSAGE))
            return
        seq = form.get("seq", "")
        if not seq.isdigit() or len(seq) > 18:
            self._render(self._message(400, "Bad request", "The form is incomplete."))
            return
        handler(sid, form, int(seq))

    # --- pages and actions -----------------------------------------------------------------

    def _queue(self, notice: str = "") -> Page:
        try:
            items, refused = self.server.desk.queue()
        except _Failure as exc:
            if getattr(exc, "code", None) == ReviewErrorCode.TEMPORARILY_UNREADABLE:
                return message_page(
                    503,
                    "Drafts not readable just now",
                    "The drafts folder could not be read just now. Try again.",
                    demo=self.server.desk.demo_mode,
                    retry=f"{self.server.base}/queue",
                )
            return self._message(500, "Review unavailable", _describe(exc)[0])
        if self.server.desk.demo_mode:
            sample_ids = [i.story.story_id for i in items] + [r.story_id for r in refused]
            if len(sample_ids) == 1:
                return self._story(sample_ids[0], StoryView())
        return Page(
            200,
            queue_page(
                items,
                refused,
                stopped=self.server.stopped(),
                demo=self.server.desk.demo_mode,
                gates={i.story.story_id: self.server.desk.gate(i) for i in items},
                notice=notice,
                base=self.server.base,
            ),
        )

    def _story(self, sid: str, view: StoryView, status: int = 200) -> Page:
        try:
            item = self.server.desk.item(sid)
        except _Failure as exc:
            # The action's own error first: it is not the same as "cannot show the draft now".
            lines = list(dict.fromkeys((*view.error, *_describe(exc))))
            if sid in self.server.recorded:
                lines.insert(0, self.server.recorded[sid])
            text = " ".join(lines)
            if getattr(exc, "code", None) == ReviewErrorCode.TEMPORARILY_UNREADABLE:
                return message_page(
                    503,
                    "Draft not readable just now",
                    text,
                    demo=self.server.desk.demo_mode,
                    retry=f"{self.server.base}/story/{sid}",
                )
            code = 404 if getattr(exc, "code", None) == ReviewErrorCode.STORY_NOT_FOUND else 409
            return self._message(code, "Draft unavailable", text)
        stopped = self.server.stopped()
        scheduling = self.server.scheduler is not None and not stopped
        defaults = self.server.defaults() if self.server.defaults is not None else None
        page = story_page(
            item,
            self.server.token,
            view,
            None,
            stopped=stopped,
            scheduling=scheduling,
            defaults=defaults,
            fact_check=self.server.desk.fact_check(item),
            gate=self.server.desk.gate(item),
            x_state=self.server.desk.x_state(item),
            demo=self.server.desk.demo_mode,
            demo_example=self.server.demo_example,
            records=self.server.desk.records(item.current.brief),
            base=self.server.base,
        )
        self.server.recorded.pop(sid, None)  # the draft itself shows it now
        return Page(status, page)

    def _edit(self, sid: str, form: dict[str, str], seq: int) -> None:
        desk = self.server.desk
        texts = {name[4:]: value for name, value in form.items() if name.startswith("seg-")}
        full = frozenset(name[5:] for name in form if name.startswith("full-"))
        if form.get("action") == "save":
            try:
                desk.save_edit(sid, texts, seq, self.server.clock(), full)
            except _Failure as exc:
                view = StoryView(texts=texts, full_range=full, error=_describe(exc), focus="edit")
                if _was_recorded(exc):
                    self.server.recorded[sid] = EDIT_RECORDED
                    view = StoryView(error=_describe(exc), focus="edit")
                self._render(self._story(sid, view, 409))
                return
            self.server.recorded[sid] = EDIT_RECORDED
            self._redirect(sid, "decision" if desk.demo_mode else "edit")
            return
        try:
            preview = desk.preview(desk.item(sid), texts, full)
        except _Failure as exc:
            view = StoryView(texts=texts, full_range=full, error=_describe(exc), focus="edit")
            self._render(self._story(sid, view, 409))
            return
        self._render(
            self._story(sid, StoryView(texts=texts, full_range=full, preview=preview, focus="edit"))
        )

    def _repost_sheet(self, sid: str, form: dict[str, str], seq: int) -> None:
        self._sheet(sid, form, seq, repost=True)

    def _sheet(self, sid: str, form: dict[str, str], seq: int, *, repost: bool = False) -> None:
        try:
            item = self.server.desk.item(sid)
            if item.seq != seq:
                raise PublicationError(PublicationErrorCode.REVIEW_STALE)
            sheet = self.server.desk.approval_candidate(
                sid,
                form.get("channel_id", ""),
                form.get("due_at", ""),
                self.server.clock(),
                repost=repost,
            )
            x_sheet = self.server.desk.x_sheet(sid, sheet)
            pending = Confirmation(secrets.token_urlsafe(32), item.subject(), seq, sheet, x_sheet)
            if repost:
                matches = self.server.desk.repost_history(item, sheet)
                if not matches:
                    raise PublicationError(PublicationErrorCode.REPOST_CONFIRMATION_REQUIRED)
                pending.repost_history = fingerprint(matches)
            self.server.confirmations[sid] = pending
        except _Failure as exc:
            self._render(
                self._story(
                    sid,
                    StoryView(
                        error=_describe(exc),
                        focus="approve",
                        channel_id=form.get("channel_id", ""),
                        due_at=form.get("due_at", ""),
                    ),
                    409,
                )
            )
            return
        self._render(
            self._story(
                sid,
                StoryView(
                    sheet=sheet,
                    x_sheet=x_sheet,
                    confirmation=pending.key,
                    focus="approve",
                    repost=repost,
                ),
            )
        )

    def _approve(self, sid: str, form: dict[str, str], seq: int) -> None:
        try:
            pending = self.server.confirmations.get(sid)
            if (
                pending is None
                or not _equal(form.get("confirmation", ""), pending.key)
                or seq != pending.seq
                or form.get("confirm") != "yes"
                or set(form) - {"rating"}
                != (
                    {"seq", "confirmation", "confirm", "typed"}
                    if pending.repost_history
                    else {"seq", "confirmation", "confirm"}
                )
            ):
                raise PublicationError(PublicationErrorCode.REVIEW_STALE)
            item = self.server.desk.item(sid)
            if item.subject() != pending.subject:
                raise PublicationError(PublicationErrorCode.REVIEW_STALE)
            if pending.completed_seq is not None:
                if (
                    item.seq == pending.completed_seq
                    and item.approval is not None
                    and item.approval.approval_id == pending.candidate.approval_id
                ):
                    if pending.warning:
                        self._render(
                            self._story(sid, StoryView(error=pending.warning, focus="approve"))
                        )
                    else:
                        self._redirect(sid, "approve")
                    return
                raise PublicationError(PublicationErrorCode.REVIEW_STALE)
            candidate = self.server.desk.approval_candidate(
                sid,
                pending.candidate.channel_id,
                pending.candidate.due_at,
                self.server.clock(),
                repost=pending.repost_history is not None,
            )
            post = self.server.desk.x_sheet(sid, candidate)
            if item.seq != pending.seq or candidate != pending.candidate or post != pending.x_post:
                raise PublicationError(PublicationErrorCode.REVIEW_STALE)
            _, decision = self.server.desk.approve(
                sid,
                candidate.channel_id,
                candidate.due_at,
                confirmation_phrase(candidate.approval_id),
                seq,
                self.server.clock(),
                x_digest(post),
                repost_typed=form.get("typed") if pending.repost_history is not None else None,
                history_sha256=pending.repost_history,
                rating=parse_rating(form.get("rating")),
            )
            pending.completed_seq = decision.seq
        except _Failure as exc:
            if _was_recorded(exc):
                self.server.recorded[sid] = APPROVAL_RECORDED
                # The recorded decision itself, so nothing has to be read again here.
                if pending is not None and exc.decision is not None:
                    pending.completed_seq = exc.decision.seq
                    pending.warning = _describe(exc)
            self._render(self._story(sid, StoryView(error=_describe(exc), focus="approve"), 409))
            return
        self.server.recorded[sid] = APPROVAL_RECORDED
        self._redirect(sid, "approve")

    def _cancel(self, sid: str, form: dict[str, str], seq: int) -> None:
        pending = self.server.confirmations.get(sid)
        if pending is not None and _equal(form.get("confirmation", ""), pending.key):
            del self.server.confirmations[sid]
        self._redirect(sid, "approve")

    def _reject(self, sid: str, form: dict[str, str], seq: int) -> None:
        try:
            self.server.desk.reject(sid, form.get("typed", ""), seq, self.server.clock())
        except _Failure as exc:
            if _was_recorded(exc):
                self.server.recorded[sid] = REJECTION_RECORDED
            self._render(
                self._story(
                    sid,
                    StoryView(error=_describe(exc), focus="reject", typed=form.get("typed", "")),
                    409,
                )
            )
            return
        self.server.recorded[sid] = REJECTION_RECORDED
        self._redirect(sid, "decision")

    def _schedule(self, sid: str, form: dict[str, str], seq: int) -> None:
        """One owner-confirmed submission. Whatever the provider answered is in the ledger; the
        redirected page shows it. Nothing here retries."""
        before, asked = self._submissions(sid), []
        scheduler = self.server.scheduler

        def provider() -> SchedulingProvider:
            asked.append(True)  # from here a request may be made
            return scheduler()

        try:
            self.server.desk.schedule(
                sid,
                form.get("approval_id", ""),
                form.get("typed", ""),
                seq,
                provider if scheduler is not None else None,
                self.server.clock(),
            )
        except _Failure as exc:
            # A request may have been made before the failure (LinkedIn, say, then X failed).
            if asked:
                self._note_submissions(sid, before)
            status = (
                403 if getattr(exc, "code", None) == ReviewErrorCode.SCHEDULING_DISABLED else 409
            )
            self._render(
                self._story(
                    sid,
                    StoryView(error=_describe(exc), focus="schedule", typed=form.get("typed", "")),
                    status,
                )
            )
            return
        self._note_submissions(sid, before, sent=True)
        self._redirect(sid, "schedule")

    def _submissions(self, sid: str) -> dict[str, str] | None:
        """Approval id -> recorded outcome; None if the ledger cannot be read."""
        try:
            return {p.approval_id: p.state for p in self.server.desk.submissions(sid)}
        except (*_Failure, sqlite3.Error):
            return None

    def _note_submissions(
        self, sid: str, before: dict[str, str] | None, sent: bool = False
    ) -> None:
        after = self._submissions(sid)
        new = [s for key, s in (after or {}).items() if before is not None and key not in before]
        if new:
            self.server.recorded[sid] = SUBMISSION_RECORDED.format(", ".join(new))
        elif sent or after is None or before is None:
            self.server.recorded[sid] = SUBMISSION_UNKNOWN

    def _message(self, status: int, title: str, text: str) -> Page:
        return message_page(status, title, text, demo=self.server.desk.demo_mode)

    # --- request checks --------------------------------------------------------------------

    def _host_ok(self) -> bool:
        if self.headers.get("Host") != f"{HOST}:{self.server.server_port}":
            self._render(self._message(400, "Bad request", "Open the page at the printed address."))
            return False
        return True

    def _admitted_path(self) -> str | None:
        """The path inside the launch directory; None when the request was refused. Outside it
        there is one fixed page, whatever was asked for."""
        if not self._host_ok():
            return None
        head, slash, rest = urlsplit(self.path).path.removeprefix("/").partition("/")
        if not slash or not _equal(f"/{head}", self.server.base):
            self._render(self._message(404, "Not found", "Open the page at the printed address."))
            return None
        return f"/{rest}"

    def _session_ok(self) -> bool:
        if self._signed_in():
            return True
        self._render(
            self._message(
                403,
                "Not signed in",
                "Open the browser address printed by shipyap review or shipyap demo.",
            )
        )
        return False

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        site = self.headers.get("Sec-Fetch-Site")
        # Under Referrer-Policy: no-referrer, Chrome sends `Origin: null` on its own same-origin
        # form POSTs; that is accepted only with the browser's own `Sec-Fetch-Site: same-origin`.
        null_same_origin = origin == "null" and site == "same-origin"
        if (
            origin is not None and origin != self.server.origin and not null_same_origin
        ) or site not in (None, "same-origin"):
            self._render(self._message(403, "Refused", "Cross-site requests are refused."))
            return False
        return True

    def _start_session(self, query: str) -> None:
        try:
            fields = parse_qs(query, max_num_fields=4)
        except ValueError:
            fields = {}
        claimed = self.server.claim(fields)
        # Opened again in a browser that is signed in already: nothing new is granted.
        again = not claimed and (fields.keys() & {"token", "ticket"}) and self._signed_in()
        if not claimed and not again:
            self._render(
                self._message(
                    403,
                    "Not signed in",
                    "This address is not valid or was already used. Click a Shipyap notification, "
                    "or stop the page and start it again.",
                )
            )
            return
        # A notification link names one draft. Only a well-formed story id is followed; anything
        # else lands on the queue, so the redirect can never leave this page.
        story = fields.get("story", [""])
        valid = len(story) == 1 and re.fullmatch(r"[0-9a-f]{64}", story[0])
        cookie = (
            f"{self.server.cookie}={self.server.session}; Path={self.server.base}/; "
            "HttpOnly; SameSite=Strict"
        )
        self._see_other(f"/open/{story[0]}" if valid else "/", cookie if claimed else None)

    def _linked(self, sid: str) -> str:
        """Where a notification's link leads: its draft (decided or not, and on any error that
        does not say it is gone); when that is gone or refused, the newest draft still waiting;
        else the queue. The last two say so."""
        desk = self.server.desk
        try:
            desk.item(sid)
            return f"/story/{sid}"
        except _Failure as exc:
            if getattr(exc, "code", None) not in _GONE:
                return f"/story/{sid}"  # perhaps only for a moment: that page shows the error
        try:
            waiting = [i.story for i in desk.queue()[0] if i.state == ReviewState.UNAPPROVED]
        except _Failure:
            waiting = []
        if not waiting:
            return "/queue?notice=gone"
        newest = max(waiting, key=lambda s: (s.offered_at or s.first_seen_at, s.story_id))
        return f"/story/{newest.story_id}?notice=gone"

    def _signed_in(self) -> bool:
        # Any of them: another local page can add a cookie of this name, not read this one.
        good = False
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            good |= name == self.server.cookie and _equal(value, self.server.session)
        return good

    def _body(self) -> bytes | None:
        """The request's body, read once, before any lock. Its length must be one plain number;
        anything else is refused without reading."""
        lengths = self.headers.get_all("Content-Length") or []
        length = lengths[0] if len(lengths) == 1 else ""
        if not _LENGTH.fullmatch(length) or self.headers.get("Transfer-Encoding") is not None:
            self.close_connection = True
            self._render(self._message(400, "Bad request", "The form could not be read."))
            return None
        if int(length) > MAX_BODY_BYTES:
            self.close_connection = True
            self._render(self._message(413, "Too large", "The form is too large."))
            return None
        try:
            body = self.rfile.read(int(length))
        except OSError:
            body = b""
        if len(body) != int(length):
            self.close_connection = True
            return None
        return body

    def _form(self, body: bytes) -> dict[str, str] | None:
        kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if kind != "application/x-www-form-urlencoded":
            self._render(self._message(400, "Bad request", "The form could not be read."))
            return None
        try:
            parsed = parse_qs(
                body.decode("utf-8"), keep_blank_values=True, max_num_fields=MAX_FIELDS
            )
        except (UnicodeDecodeError, ValueError):
            self._render(self._message(400, "Bad request", "The form could not be read."))
            return None
        if any(len(values) != 1 for values in parsed.values()):
            self._render(self._message(400, "Bad request", "A form field was repeated."))
            return None
        return {name: values[0] for name, values in parsed.items()}

    def _token_ok(self, form: dict[str, str]) -> bool:
        if _equal(form.pop("token", ""), self.server.token):
            return True
        self._render(self._message(403, "Refused", "The form is not from this session."))
        return False

    # --- responses -------------------------------------------------------------------------

    def _render(self, page: Page, *, retry: bool = True) -> None:
        data = page.html.encode("utf-8")
        self.send_response(page.status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        if page.status == 503 and retry:
            self.send_header("Retry-After", str(RETRY_SECONDS))
        self._finish_headers(len(data))
        self.wfile.write(data)

    def _redirect(self, sid: str, section: str = "decision") -> None:
        self._see_other(f"/story/{sid}?panel={section}#{section}")

    def _see_other(self, path: str, cookie: str | None = None) -> None:
        """Only ever answers a request that knew the launch path, and stays inside it."""
        self.send_response(HTTPStatus.SEE_OTHER)
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Location", f"{self.server.base}{path}")
        self._finish_headers(0)

    def _finish_headers(self, length: int) -> None:
        for name, value in _HEADERS:
            self.send_header(name, value)
        self.send_header("Content-Length", str(length))
        self.end_headers()


GONE_NOTICE = (
    "The draft from that notification is no longer available. "
    "You are seeing what is waiting for you now."
)


EDIT_RECORDED = "Already recorded: your edit of this draft was saved. Do not submit it again."
APPROVAL_RECORDED = "Already recorded: your approval. Do not submit it again. Nothing was sent."
REJECTION_RECORDED = "Already recorded: your rejection of this draft."
SUBMISSION_RECORDED = (
    "Already recorded: the request to Buffer for this draft was made (outcome: {}). Do not submit "
    "it again."
)
SUBMISSION_UNKNOWN = "A request to Buffer for this draft may have been made. Check Buffer and do not submit it again."


def _was_recorded(exc: Exception) -> bool:
    return getattr(exc, "code", None) == ReviewErrorCode.EVAL_CASE_NOT_SAVED


def _gone_notice(query: str) -> bool:
    """Only the one fixed notice exists; no text from the address is ever shown."""
    try:
        return parse_qs(query, max_num_fields=4).get("notice") == ["gone"]
    except ValueError:
        return False


def _describe(exc: Exception) -> tuple[str, ...]:
    """A fixed code and message, plus the editorial schema details (never input values)."""
    code = getattr(exc, "code", "ERROR")
    lines = [f"{code}: {exc}" if isinstance(exc, PublicationError) else str(exc)]
    lines.extend(getattr(exc, "details", ()))
    return tuple(lines)


def _equal(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))
