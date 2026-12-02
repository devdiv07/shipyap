"""A notification's link opens the review page hours later too: one page per port, a page that
cannot be frozen by an idle connection, sessions that do not sign each other out, and a fallback
when the linked draft is gone. Loopback only, like tests/test_review.py."""

import builtins
import ctypes
import errno
import http.client
import http.server
import os
import re
import socket
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from email.message import Message
from http.cookiejar import CookieJar
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlsplit
from urllib.request import Request

import pytest
from publication_fake import CHANNEL, DUE, NOW, channel_reply, create_ok
from test_review import (
    _CONNECT,
    SEGMENTS,
    Client,
    ScriptedPublisher,
    Work,
    approve_current,
    reject_phrase,
)
from test_review import serve as review_serve  # noqa: F401  (fixture)

from shipyap.automation import launch
from shipyap.automation.initialise import initialise
from shipyap.automation.review import serve as review_command
from shipyap.publication import buffer
from shipyap.publication import ledger as ledger_module
from shipyap.publication.errors import PublicationError, PublicationErrorCode
from shipyap.publication.ledger import IntentState, Ledger, ReviewKind
from shipyap.review import server as server_module
from shipyap.review.server import HOST, ReviewServer
from shipyap.review.service import ReviewError, ReviewErrorCode, ReviewState, schedule_phrase
from shipyap.stories.errors import StoryError, StoryErrorCode

GONE = "f" * 64


@pytest.fixture
def serve(review_serve):  # noqa: F811  (the shared fixture, under this module's name)
    return review_serve


@pytest.fixture
def work(tmp_path):
    return Work(tmp_path)


def open_link(client, story):
    status, headers, _ = client.request("GET", f"{client.link()}&story={story}")
    assert status == 303
    if headers["Location"].startswith("/open/"):  # the session first, then the draft
        status, headers, _ = client.request("GET", headers["Location"])
        assert status == 303
    return headers["Location"]


def raw(client) -> socket.socket:
    sock = socket.socket()
    sock.settimeout(10)
    _CONNECT(sock, (HOST, client.server.server_port))
    return sock


# --- one page per port ------------------------------------------------------------------------


def test_a_second_page_cannot_share_a_running_pages_port(work, serve):
    client = serve(work.desk())
    with pytest.raises(OSError):
        ReviewServer(work.desk(), client.server.server_port).server_close()
    assert client.request("GET", "/")[0] == 200


def test_a_port_is_free_again_once_its_page_has_stopped(work):
    first = ReviewServer(work.desk(), 0)
    port = first.server_port
    assert first.daemon_threads  # an idle connection never keeps a stopped page alive
    first.server_close()
    ReviewServer(work.desk(), port).server_close()


# --- an idle or slow connection never freezes the page ----------------------------------------


def test_an_idle_connection_does_not_block_the_page(work, serve):
    client = serve(work.desk())
    with raw(client):
        started = time.monotonic()
        assert client.request("GET", "/")[0] == 200
        assert time.monotonic() - started < 5


def test_a_post_whose_body_never_arrives_does_not_block_the_page(work, serve):
    client = serve(work.desk())
    with raw(client) as slow:
        slow.sendall(
            f"POST {client.base}/story/{work.sid}/reject HTTP/1.1\r\nHost: {HOST}:{client.server.server_port}\r\n"
            f"Cookie: {client.cookie}\r\nContent-Type: application/x-www-form-urlencoded\r\n"
            "Content-Length: 500\r\n\r\ntoken=".encode()
        )
        time.sleep(0.3)
        started = time.monotonic()
        assert client.request("GET", "/")[0] == 200
        assert time.monotonic() - started < 5
    assert work.desk().item(work.sid).state == ReviewState.UNAPPROVED


def test_an_idle_connection_is_closed_after_the_time_limit(work, serve):
    client = serve(work.desk())
    handler = client.server.RequestHandlerClass
    assert handler.timeout == 10
    with raw(client) as idle:
        idle.settimeout(20)
        assert idle.recv(1) == b""


def test_requests_are_still_handled_one_at_a_time(work, serve, monkeypatch):
    desk = work.desk()
    client = serve(desk)
    real, inside, most = desk.queue, [], []

    def slow():
        inside.append(1)
        most.append(len(inside))
        time.sleep(0.2)
        inside.pop()
        return real()

    monkeypatch.setattr(desk, "queue", slow)
    answers = []
    many = [
        threading.Thread(target=lambda: answers.append(client.request("GET", "/")[0]))
        for _ in range(4)
    ]
    for thread in many:
        thread.start()
    for thread in many:
        thread.join()
    assert answers == [200] * 4 and max(most) == 1
    # Only a threaded server can answer while a connection is idle; both hold together.
    with raw(client):
        assert client.request("GET", "/")[0] == 200


class Held:
    """A desk whose queue page blocks until released: an action in progress."""

    def __init__(self, desk, monkeypatch, **server):
        self.entered, self.release, self.finished = (threading.Event() for _ in range(3))
        real = desk.queue

        def queue():
            self.entered.set()
            assert self.release.wait(20)
            self.finished.set()
            return real()

        monkeypatch.setattr(desk, "queue", queue)
        self.server = ReviewServer(desk, 0, clock=lambda: NOW, **server)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.client = Client(self.server)
        self.client.sign_in()
        self.start(lambda: self.client.request("GET", "/"))
        assert self.entered.wait(5)

    @staticmethod
    def start(call):
        def quiet():
            try:
                call()
            except (OSError, http.client.HTTPException):
                pass  # the page stopped before answering

        thread = threading.Thread(target=quiet, daemon=True)
        thread.start()
        return thread

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def test_stopping_the_page_waits_for_an_action_in_progress(work, monkeypatch):
    held = Held(work.desk(), monkeypatch)
    closing = held.start(held.close)
    closing.join(0.5)
    assert closing.is_alive() and not held.finished.is_set()
    held.release.set()
    closing.join(10)
    assert not closing.is_alive() and held.finished.is_set()
    assert held.server.lock.locked()  # and nothing starts after it


def test_stopping_waits_however_long_the_action_takes(work, monkeypatch):
    """One Schedule can make four slow Buffer requests: no fixed limit covers it."""
    for limit in ("CLOSE_SECONDS", "CLOSE_NOTE_SECONDS"):
        monkeypatch.setattr(server_module, limit, 0.2, raising=False)
    held = Held(work.desk(), monkeypatch)
    closing = held.start(held.close)
    closing.join(2)
    ended = not closing.is_alive()
    held.release.set()
    closing.join(10)
    assert not ended, "server_close returned while the action was still running"
    assert held.finished.is_set()


def test_a_lost_console_does_not_cut_the_wait_short(work, monkeypatch):
    monkeypatch.setattr(server_module, "CLOSE_NOTE_SECONDS", 0.1)

    def lost():
        raise BrokenPipeError

    held = Held(work.desk(), monkeypatch, waiting=lost)
    closing = held.start(held.close)
    closing.join(1)
    assert closing.is_alive() and not held.finished.is_set()
    held.release.set()
    closing.join(10)
    assert not closing.is_alive() and not held.server.abandoned


def test_a_second_ctrl_c_stops_waiting(work, monkeypatch):
    monkeypatch.setattr(server_module, "CLOSE_NOTE_SECONDS", 0.1)

    def pressed():
        raise KeyboardInterrupt

    held = Held(work.desk(), monkeypatch, waiting=pressed)
    with pytest.raises(KeyboardInterrupt):
        held.close()
    assert held.server.abandoned and not held.finished.is_set()
    held.release.set()


@pytest.mark.parametrize("abandoned", [True, False])
def test_the_command_says_when_an_action_was_abandoned(tmp_path, monkeypatch, capsys, abandoned):
    def forced(server):
        server.abandoned = abandoned
        raise KeyboardInterrupt

    def page(server):
        raise KeyboardInterrupt

    def no_console(*_args, **_kwargs):
        raise OSError

    monkeypatch.setattr(launch, "open", no_console, raising=False)  # it would write to ours
    monkeypatch.setattr(ReviewServer, "serve_forever", page)
    monkeypatch.setattr(ReviewServer, "server_close", forced)
    monkeypatch.setattr(buffer, "publishing_enabled", lambda: False)
    cfg = initialise(tmp_path / "ws", "sample-owner/retry-lab")
    assert review_command(cfg.workspace_root / "pros.toml", 0) == (1 if abandoned else 0)
    assert ("STOPPED_EARLY" in capsys.readouterr().out) == abandoned


def test_an_action_waiting_its_turn_at_ctrl_c_never_runs(work, monkeypatch):
    approval, decision = approve_current(work.desk(), work.sid)
    publisher = ScriptedPublisher(channel_reply(), create_ok())
    held = Held(work.desk(), monkeypatch, scheduler=publisher)
    queued = held.start(
        lambda: held.client.post(
            f"/story/{work.sid}/schedule",
            seq=str(decision.seq),
            approval_id=approval.approval_id,
            typed=schedule_phrase(approval.approval_id),
        )
    )
    time.sleep(0.5)  # it is waiting for the lock
    closing = held.start(held.close)
    time.sleep(0.5)
    held.release.set()
    closing.join(10)
    queued.join(3)
    time.sleep(0.3)
    assert held.finished.is_set() and not closing.is_alive()
    assert publisher.built == 0 and publisher.transport.bodies == []
    with Ledger.open(work.ledger, create=False) as ledger:
        assert ledger.get_intent(approval.approval_id) is None


# --- Content-Length, slow senders, connection cap ---------------------------------------------


def send(client, sid, *lengths: bytes, host: str | None = None, body=b"", extra=b"") -> bytes:
    """One POST with exactly these Content-Length values; what came back."""
    host = host or f"{HOST}:{client.server.server_port}"
    with raw(client) as sock:
        sock.sendall(
            f"POST {client.base}/story/{sid}/reject HTTP/1.1\r\nHost: {host}\r\n"
            f"Cookie: {client.cookie}\r\n"
            "Content-Type: application/x-www-form-urlencoded\r\n".encode()
            + b"".join(b"Content-Length: " + length + b"\r\n" for length in lengths)
            + extra
            + b"\r\n"
            + body
        )
        received = b""
        try:
            while chunk := sock.recv(4096):
                received += chunk
        except ConnectionError:
            pass
        return received


@pytest.mark.parametrize(
    "lengths",
    [
        (b"0000000500",),
        (b"\xb2",),  # a superscript two: str.isdigit() accepts it, int() does not
        (b"\xd9\xa3",),
        (b"+5",),
        (b"-1",),
        (b"5, 5",),
        (b"1e3",),
        (b"0x10",),
        (b"1_0",),
        (b"",),
        (),
        (b"0", b"0"),
        (b"9" * 30,),
    ],
    ids="zeros superscript arabic plus minus list exp hex underscore empty none two long".split(),
)
def test_an_odd_content_length_is_refused_without_reading(work, serve, lengths):
    client = serve(work.desk())
    started = time.monotonic()
    assert send(client, work.sid, *lengths).split(b" ", 2)[1:2] == [b"400"]
    assert time.monotonic() - started < 5
    assert work.desk().item(work.sid).state == ReviewState.UNAPPROVED


def test_a_chunked_body_is_refused(work, serve):
    client = serve(work.desk())
    extra = b"Transfer-Encoding: chunked\r\n"
    assert send(client, work.sid, b"0", extra=extra).split(b" ", 2)[1:2] == [b"400"]


def test_a_length_over_the_limit_is_refused_without_reading(work, serve):
    client = serve(work.desk())
    assert send(client, work.sid, b"262145").split(b" ", 2)[1:2] == [b"413"]


@pytest.mark.parametrize("length", [b"500", b"0000000500"], ids=["plain", "zeros"])
@pytest.mark.parametrize("host", [None, "evil.example"], ids=["own-host", "other-host"])
@pytest.mark.parametrize("cookie", [None, "pros_review=x"], ids=["signed-out", "wrong-cookie"])
def test_a_stranger_never_holds_the_lock(work, serve, length, host, cookie):
    client = serve(work.desk())
    signed_in, client.cookie = client.cookie, cookie
    done = threading.Event()
    with raw(client) as sock:
        host = host or f"{HOST}:{client.server.server_port}"
        sock.sendall(
            f"POST {client.base}/story/{work.sid}/reject HTTP/1.1\r\nHost: {host}\r\n"
            f"Cookie: {client.cookie}\r\nContent-Length: ".encode()
            + length
            + b"\r\n\r\n"
        )

        def drip():
            try:
                while not done.wait(0.2):
                    sock.sendall(b"x")
            except OSError:
                pass

        dripping = threading.Thread(target=drip, daemon=True)
        dripping.start()
        try:
            time.sleep(0.3)
            assert client.server.lock.acquire(timeout=2), "the lock is held"
            client.server.lock.release()
            client.cookie = signed_in
            assert client.request("GET", "/")[0] == 200
        finally:
            done.set()
            dripping.join(5)


@pytest.mark.parametrize("what", ["headers", "body"])
def test_a_slow_sender_is_cut_off_at_the_total_limit(work, serve, monkeypatch, what):
    monkeypatch.setattr(server_module, "REQUEST_SECONDS", 1, raising=False)
    client = serve(work.desk())
    with raw(client) as sock:
        head = f"POST {client.base}/story/{work.sid}/reject HTTP/1.1\r\n"
        host = f"Host: {HOST}:{client.server.server_port}\r\n"
        if what == "body":
            head += f"{host}Cookie: {client.cookie}\r\nContent-Length: 500\r\n\r\n"
        sock.sendall(head.encode())
        sock.settimeout(0.2)
        started, closed = time.monotonic(), False
        while not closed and time.monotonic() - started < 5:
            try:
                sock.sendall(b"x")
                closed = sock.recv(1) == b""
            except TimeoutError:
                pass
            except OSError:
                closed = True
    assert closed, "a byte now and then keeps a thread for as long as the sender likes"


def test_connections_are_capped_and_come_back(work, serve, monkeypatch):
    monkeypatch.setattr(server_module, "MAX_CONNECTIONS", 3, raising=False)
    client = serve(work.desk())
    time.sleep(0.2)
    idle = [raw(client) for _ in range(3)]
    time.sleep(0.2)
    with raw(client) as extra:
        extra.settimeout(3)
        try:
            refused = extra.recv(1) == b""
        except TimeoutError:
            refused = False
        except OSError:
            refused = True
    for sock in idle:
        sock.close()
    time.sleep(0.5)
    assert refused, "a connection over the limit was kept"
    for _ in range(5):
        assert client.request("GET", "/")[0] == 200


# --- one action, however many requests or pages -----------------------------------------------


def together(*calls):
    """Run them at the same moment; what each answered."""
    gate, answers = threading.Barrier(len(calls)), [None] * len(calls)

    def run(index, call):
        gate.wait(5)
        answers[index] = call()[0]

    threads = [threading.Thread(target=run, args=pair) for pair in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    return answers


def slow_create():
    """A Buffer reply slow enough for every other request to arrive meanwhile (scripted)."""

    def answer(_body):
        time.sleep(0.5)
        return create_ok()

    return answer


def approve_call(client, sid):
    page = client.post(f"/story/{sid}/sheet", seq="0", channel_id=CHANNEL, due_at=DUE)[2]
    key = page.split('name=confirmation value="', 1)[1].split('"', 1)[0]
    return lambda: client.post(f"/story/{sid}/approve", seq="0", confirmation=key, confirm="yes")


def schedule_call(client, sid, approval, decision):
    return lambda: client.post(
        f"/story/{sid}/schedule",
        seq=str(decision.seq),
        approval_id=approval.approval_id,
        typed=schedule_phrase(approval.approval_id),
    )


def decisions(work):
    with Ledger.open(work.ledger, create=False) as ledger:
        return [d.decision for d in ledger.review_decisions(work.sid)]


@pytest.mark.parametrize("pages", [1, 2])
def test_concurrent_approvals_record_one(work, serve, pages):
    clients = [serve(work.desk()) for _ in range(pages)]
    calls = [call for c in clients for call in [approve_call(c, work.sid)] * (6 // pages)]
    answers = together(*calls)
    assert decisions(work) == [ReviewKind.APPROVED]
    # A repeat of the recorded confirmation is that same approval's receipt, never a second one.
    assert set(answers) <= {303, 409} and answers.count(303) >= 1
    assert work.desk().item(work.sid).state == ReviewState.APPROVED


@pytest.mark.parametrize("pages", [1, 2])
def test_concurrent_schedules_send_one_post(work, serve, pages):
    approval, decision = approve_current(work.desk(), work.sid)
    publishers = [ScriptedPublisher(channel_reply(), slow_create()) for _ in range(pages)]
    clients = [serve(work.desk(), scheduler=p) for p in publishers]
    calls = [schedule_call(c, work.sid, approval, decision) for c in clients] * (6 // pages)
    answers = together(*calls)
    assert sum(len(p.creates()) for p in publishers) == 1
    assert answers.count(303) == 1 and set(answers) == {303, 409}
    with Ledger.open(work.ledger, create=False) as ledger:
        (intent,) = ledger.list_intents()
    assert intent.state == IntentState.ACCEPTED


def test_two_pages_on_one_ledger_see_each_others_decision(work, serve):
    first, second = serve(work.desk()), serve(work.desk())
    late = approve_call(second, work.sid)
    assert first.post(f"/story/{work.sid}/reject", seq="0", typed=reject_phrase(work.sid))[0] == 303
    assert late()[0] == 409
    assert decisions(work) == [ReviewKind.REJECTED]


def test_a_stale_page_cannot_reject_what_another_page_approved(work, serve):
    first, second = serve(work.desk()), serve(work.desk())
    assert approve_call(first, work.sid)()[0] == 303
    late = second.post(f"/story/{work.sid}/reject", seq="0", typed=reject_phrase(work.sid))
    assert late[0] == 409
    assert decisions(work) == [ReviewKind.APPROVED]


def test_opposite_decisions_on_two_pages_at_once_record_one(work, serve):
    first, second = serve(work.desk()), serve(work.desk())
    approve = approve_call(first, work.sid)
    path, typed = f"/story/{work.sid}/reject", reject_phrase(work.sid)
    answers = together(approve, lambda: second.post(path, seq="0", typed=typed))
    assert sorted(answers) == [303, 409]
    assert len(decisions(work)) == 1


# --- two pages, two sessions ------------------------------------------------------------------


class Browser:
    """A browser's cookie rules (the standard library's): a cookie goes to every port of its host,
    and only to paths under its Path."""

    def __init__(self):
        self.jar = CookieJar()

    def visit(self, client, path, raw=False):
        target = f"http://{HOST}:{client.server.server_port}{'' if raw else client.base}{path}"
        client.cookie = self.sent(target)
        status, headers, page = client.request("GET", path, raw=raw)
        message = Message()
        if "Set-Cookie" in headers:
            message["Set-Cookie"] = headers["Set-Cookie"]
        self.jar.extract_cookies(SimpleNamespace(info=lambda: message), Request(target))
        return status, headers, page

    def sent(self, url):
        request = Request(url)
        self.jar.add_cookie_header(request)
        return request.get_header("Cookie")


def test_another_port_is_never_sent_the_session(work, serve):
    """The reviewer's scenario: with a page signed in, the owner opens any other local page."""
    client, browser = serve(work.desk()), Browser()
    assert browser.visit(client, client.link())[0] == 303
    assert browser.visit(client, "/")[0] == 200  # signed in
    for path in ("/", "/queue", f"/story/{work.sid}", "/favicon.ico", client.base[:-1] + "/"):
        assert browser.sent(f"http://{HOST}:1{path}") is None, path
    # A real listener on another port, asked for "/" by that browser.
    with socket.socket() as other:
        other.bind((HOST, 0))
        other.listen(1)
        port = other.getsockname()[1]
        with socket.socket() as caller:
            _CONNECT(caller, (HOST, port))
            cookie = browser.sent(f"http://{HOST}:{port}/")
            header = f"Cookie: {cookie}\r\n" if cookie else ""
            caller.sendall(f"GET / HTTP/1.1\r\nHost: {HOST}:{port}\r\n{header}\r\n".encode())
            accepted, _ = other.accept()
            with accepted:
                got = accepted.recv(4096)
    assert b"Cookie" not in got and client.base.encode() not in got


def test_the_session_cookie_is_bound_to_the_launch_path(work, serve):
    client = serve(work.desk())
    cookie = client.request("GET", client.link())[1]["Set-Cookie"]
    assert re.fullmatch(r"/[A-Za-z0-9_-]{43}", client.base)
    assert cookie.split("; ")[1:] == [f"Path={client.base}/", "HttpOnly", "SameSite=Strict"]
    assert serve(work.desk()).base != client.base


def test_nothing_outside_the_launch_path_reveals_it(work, serve):
    client = serve(work.desk())
    query = urlsplit(client.server.start_url).query
    paths = ["/", "/queue", f"/story/{work.sid}", f"/?{query}", client.base, client.base + "x/"]
    paths += ["/key", "/ticket", "//", "/%2e%2e" + client.base + "/"]
    for path in paths:
        for method in ("GET", "POST"):
            form = {"secret": "x", "token": "x"} if method == "POST" else None
            status, headers, page = client.request(method, path, form, raw=True)
            seen = page + str(headers)
            assert status == 404, (method, path)
            assert client.base not in seen and "Location" not in headers
            assert "Set-Cookie" not in headers and work.sid not in seen


def test_every_link_and_form_stays_inside_the_launch_path(work, serve):
    client = serve(work.desk())
    for path in ("/", f"/story/{work.sid}"):
        page = client.request("GET", path)[2]
        targets = re.findall(r"(?:href|action)=[\"']?([^\s\"'>]+)", page)
        assert targets
        for target in targets:
            assert target.startswith((f"{client.base}/", "#")), target


def test_the_secrets_are_all_different(work, serve):
    client = serve(work.desk())
    server = client.server
    link = urlsplit(server.start_url).query.removeprefix("token=")
    ticket = client.link().removeprefix("/?ticket=")
    secrets = {link, client.key, ticket, server.token, server.session, server.base[1:]}
    assert len(secrets) == 6
    page = client.request("GET", f"/story/{work.sid}")[2]
    for secret in (link, client.key, ticket, server.session):
        assert secret not in page


@pytest.mark.parametrize("kind", ["printed", "ticket"])
def test_a_sign_in_address_from_browser_history_opens_nothing(work, serve, kind):
    client = serve(work.desk())  # has used the printed link
    used = f"/?{urlsplit(client.server.start_url).query}" if kind == "printed" else client.link()
    if kind == "ticket":
        status, headers, _ = client.request("GET", used)
        assert status == 303 and "?" not in headers["Location"]
    signed_in, client.cookie = client.cookie, None
    status, headers, page = client.request("GET", used)
    assert status == 403 and "Set-Cookie" not in headers and "already used" in page
    # Opened again where the owner is signed in: the page, and no new cookie.
    client.cookie = signed_in
    status, headers, _ = client.request("GET", used)
    assert status == 303 and headers["Location"] == "/" and "Set-Cookie" not in headers


def test_the_printed_link_still_opens_the_page_once_after_the_launcher_used_it(work, serve):
    client = Client(serve(work.desk()).server)
    server = client.server
    server._link = "l" * 43
    server._key = None
    status, _, key = client.grant("key", "l" * 43)
    assert status == 200
    client.key = key
    assert client.request("GET", client.link())[0] == 303  # the launcher's browser
    assert client.request("GET", "/?token=" + "l" * 43)[0] == 303  # Ctrl+click
    assert client.request("GET", "/?token=" + "l" * 43)[0] == 403


def test_a_used_printed_link_gives_no_key(work, serve):
    client = serve(work.desk())
    client.server._key = None
    link = urlsplit(client.server.start_url).query.removeprefix("token=")
    assert client.grant("key", link)[0] == 403


def test_a_key_is_given_once(work, serve):
    client = serve(work.desk())
    client.server._link = "l" * 43
    assert client.grant("key", "l" * 43)[0] == 403


@pytest.mark.parametrize("secret", ["", "x", "é", "a" * 43])
def test_a_wrong_secret_gets_no_key_or_ticket(work, serve, secret):
    client = serve(work.desk())
    assert client.grant("key", secret)[0] == client.grant("ticket", secret)[0] == 403
    assert client.request("GET", f"/?ticket={quote(secret)}", headers={"Cookie": "a=b"})[0] == 403


def test_a_ticket_expires_and_old_ones_make_room(work, serve, monkeypatch):
    client = serve(work.desk())
    client.cookie = None
    first = client.link()
    for _ in range(server_module.MAX_TICKETS):
        last = client.link()
    assert client.request("GET", first)[0] == 403
    assert client.request("GET", last)[0] == 303
    monkeypatch.setattr(server_module, "TICKET_SECONDS", -1)
    assert client.request("GET", client.link())[0] == 403


def test_tickets_from_one_tick_of_the_clock_are_dropped_oldest_first(work, serve, monkeypatch):
    server = serve(work.desk()).server
    monkeypatch.setattr(server_module, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    made = [server.ticket(server._key) for _ in range(server_module.MAX_TICKETS * 3)]
    assert list(server._tickets) == made[-server_module.MAX_TICKETS :]


@pytest.mark.parametrize("headers", [{"Origin": "null"}, {"Sec-Fetch-Site": "same-origin"}])
@pytest.mark.parametrize("name", ["key", "ticket"])
def test_no_web_page_can_ask_for_a_key_or_ticket(work, serve, headers, name):
    client = serve(work.desk())
    assert client.grant(name, client.key, headers=headers)[0] == 403
    assert client.request("GET", f"/{name}")[0] == 404


def test_a_busy_page_still_answers_the_handler(work, serve):
    client = serve(work.desk())
    link = client.link()
    with client.server.lock:  # an action in progress, a Buffer request say
        started = time.monotonic()
        try:
            answered = client.request("GET", link)[0]
        except TimeoutError:
            answered = None
        assert answered == 303, "a busy page looks dead"
        status, headers, _ = client.grant("ticket", client.key)
        assert status == 200 and time.monotonic() - started < 2
        assert headers["X-Shipyap-Page"] == f"pros_review_{client.server.server_port}"


def test_the_handler_script_and_the_page_agree(work, serve):
    server = serve(work.desk()).server
    script = (Path(__file__).parents[1] / "scripts" / "review-link.ps1").read_text("utf-8")
    pattern = re.search(r"^\$ShipyapUrlPattern = '(.+)'", script, re.M).group(1)
    found = re.fullmatch(pattern.replace(r"\z", ""), server.start_url)
    assert found and found.group(1) == f"{server.origin}{server.base}/"
    assert f"Headers['{server_module.PAGE_HEADER}'] -cne \"pros_review_$Port\"" in script
    assert '"secret=$Secret"' in script


def test_two_pages_stay_signed_in_together_and_get_only_their_own_session(work, serve):
    """Browsers share cookies across ports of 127.0.0.1; the launch path keeps them apart."""
    first, second = serve(work.desk()), serve(work.desk())
    browser, sessions = Browser(), {}
    for client in (first, second):
        assert browser.visit(client, client.link())[0] == 303
    for client in (first, second):
        assert browser.visit(client, "/")[0] == 200
        name, _, sessions[client] = client.cookie.partition("=")
        assert name == f"pros_review_{client.server.server_port}"
        assert ";" not in client.cookie, "the other page's session was sent too"
    assert sessions[first] != sessions[second]
    # Neither page opens under the other's path, whichever cookie comes with it.
    for own, other in ((first, second), (second, first)):
        assert browser.visit(other, own.base + "/", raw=True)[0] == 404


def test_another_pages_cookie_never_opens_this_page(work, serve):
    first, second = serve(work.desk()), serve(work.desk())
    own = first.cookie
    first.cookie = second.cookie
    assert first.request("GET", "/")[0] == 403
    first.cookie = f"pros_review={own.split('=', 1)[1]}"  # the old shared name
    assert first.request("GET", "/")[0] == 403


def test_a_planted_cookie_does_not_lock_the_owner_out(work, serve):
    client = serve(work.desk())
    client.cookie = f"pros_review_{client.server.server_port}=planted; {client.cookie}"
    assert client.request("GET", "/")[0] == 200


# --- the linked draft is gone -----------------------------------------------------------------


def test_a_link_to_a_present_draft_opens_it_without_a_notice(work, serve):
    client = serve(work.desk())
    assert open_link(client, work.sid) == f"/story/{work.sid}"
    assert open_link(client, GONE) != f"/story/{GONE}"
    assert "no longer available" not in client.request("GET", f"/story/{work.sid}")[2]


def test_a_link_to_a_decided_draft_still_opens_that_draft(work, serve):
    desk = work.desk()
    client = serve(desk)
    page = client.request("GET", f"/story/{work.sid}")[2]
    seq = page.split("name=seq value=", 1)[1].split(">", 1)[0]
    client.post(f"/story/{work.sid}/reject", seq=seq, typed=reject_phrase(work.sid))
    assert work.desk().item(work.sid).state == ReviewState.REJECTED
    assert open_link(client, work.sid) == f"/story/{work.sid}"
    # Nothing waits, so a gone draft leads to the queue and says so.
    location = open_link(client, GONE)
    assert location == "/queue?notice=gone"
    status, _, text = client.request("GET", location)
    assert status == 200 and "no longer available" in text and GONE not in text


def test_a_link_to_a_gone_draft_opens_the_newest_waiting_one_with_a_notice(work, serve):
    client = serve(work.desk())
    location = open_link(client, GONE)
    assert location == f"/story/{work.sid}?notice=gone"
    status, _, page = client.request("GET", location)
    assert status == 200 and "no longer available" in page and work.sid in page
    # A warning, read before the post that is not the one the owner clicked.
    notice = page.index("no longer available")
    assert notice < page.index("<h1>Post</h1>")
    assert page[:notice].endswith(
        "<div class=notice role=alert>The draft from that notification is "
    )


def test_the_newest_waiting_draft_is_the_one_offered_last(work, serve, monkeypatch):
    desk = work.desk()
    client = serve(desk)

    def entry(sid, state, offered):
        return SimpleNamespace(
            state=state, story=SimpleNamespace(story_id=sid, offered_at=offered, first_seen_at="")
        )

    entries = [
        entry("1" * 64, ReviewState.UNAPPROVED, "2026-11-01T00:00:00Z"),
        entry("2" * 64, ReviewState.UNAPPROVED, "2026-11-03T00:00:00Z"),
        entry("3" * 64, ReviewState.UNAPPROVED, "2026-11-02T00:00:00Z"),
        entry("4" * 64, ReviewState.APPROVED, "2026-11-09T00:00:00Z"),
        entry("5" * 64, ReviewState.REJECTED, "2026-11-08T00:00:00Z"),
    ]
    monkeypatch.setattr(desk, "queue", lambda: (entries, []))
    assert open_link(client, GONE) == f"/story/{'2' * 64}?notice=gone"


def test_a_link_to_a_refused_draft_falls_back_too(work, serve):
    client = serve(work.desk())
    (work.path("link") / "story-link.json").write_text("not json", "utf-8")
    assert open_link(client, work.sid) == "/queue?notice=gone"


@pytest.mark.parametrize(
    "error",
    [
        PublicationError(PublicationErrorCode.LEDGER_UNUSABLE),
        StoryError(StoryErrorCode.BACKLOG_UNUSABLE),
        ReviewError(ReviewErrorCode.DRAFTS_DIR_INVALID),
    ],
    ids=["ledger", "backlog", "drafts"],
)
def test_a_temporary_error_never_opens_another_draft(work, serve, monkeypatch, error):
    desk = work.desk()
    client = serve(desk)
    real = desk.item

    def broken(_sid):
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(desk, "item", broken)
        # Any draft but this one is waiting: the queue works, only item() failed.
        location = open_link(client, work.sid)
        assert location == f"/story/{work.sid}"
        status, _, page = client.request("GET", location)
        assert status == 409
        assert "Draft unavailable" in page and "no longer available" not in page
    assert desk.item == real
    status, _, page = client.request("GET", location)  # the owner reloads
    assert status == 200 and "no longer available" not in page


def test_a_ledger_the_timer_is_holding_never_opens_another_draft(work, serve, monkeypatch):
    client = serve(work.desk())
    connect = sqlite3.connect

    def impatient(*args, **kwargs):
        return connect(*args, **{**kwargs, "timeout": 0.05})

    holder = connect(work.ledger, isolation_level=None)
    try:
        monkeypatch.setattr(ledger_module.sqlite3, "connect", impatient)
        holder.execute("BEGIN EXCLUSIVE")
        location = open_link(client, work.sid)
        assert location == f"/story/{work.sid}"
        status, _, page = client.request("GET", location)
        assert status == 409 and "no longer available" not in page
    finally:
        holder.close()
    status, _, page = client.request("GET", location)
    assert status == 200 and "no longer available" not in page


def test_an_unreadable_workspace_still_signs_in(work, serve, monkeypatch):
    desk = work.desk()
    client = serve(desk)

    def broken():
        raise ReviewError(ReviewErrorCode.DRAFTS_DIR_INVALID)

    monkeypatch.setattr(desk, "queue", broken)
    assert open_link(client, GONE) == "/queue?notice=gone"
    status, _, page = client.request("GET", "/queue?notice=gone")
    assert status == 500 and "Review unavailable" in page


@pytest.mark.parametrize("notice", ["<script>", "GONE", "x" * 500])
def test_only_the_fixed_notice_is_shown(work, serve, notice):
    client = serve(work.desk())
    client.request("GET", "/queue")
    status, _, page = client.request("GET", f"/queue?notice={notice}")
    assert status == 200 and notice not in page and "no longer available" not in page


# --- a draft that cannot be read just now (second review, S2) ------------------------------------


@contextmanager
def held(path: Path):
    """No other program, and no other handle of this one, can open `path` meanwhile. Windows: a
    real handle that shares nothing. Elsewhere no file can be locked like that, so opening it (or,
    for a directory, anything in it) fails with EBUSY."""
    if sys.platform != "win32":

        def busy(real):
            def call(target=".", *args, **kwargs):
                named = Path(target) if isinstance(target, (str, os.PathLike)) else None
                if named is not None and (named == path or path in named.parents):
                    raise OSError(errno.EBUSY, "busy", str(target))
                return real(target, *args, **kwargs)

            return call

        with pytest.MonkeyPatch.context() as patch:
            for module, name in ((builtins, "open"), (os, "open"), (os, "scandir")):
                patch.setattr(module, name, busy(getattr(module, name)))
            yield
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]  # fmt: skip
    # GENERIC_READ | GENERIC_WRITE, share nothing, OPEN_EXISTING, BACKUP_SEMANTICS (directories)
    access = 0x80000000 if path.is_dir() else 0xC0000000
    handle = kernel.CreateFileW(str(path), access, 0, None, 3, 0x02000000, None)
    assert handle not in (None, ctypes.c_void_p(-1).value), ctypes.get_last_error()
    try:
        with pytest.raises(OSError):  # it really is locked
            os.listdir(path) if path.is_dir() else path.read_bytes()
        yield
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


def shows_a_temporary_error(client, sid):
    location = open_link(client, sid)
    assert location == f"/story/{sid}"
    status, headers, page = client.request("GET", location)
    assert status == 503 and headers["Retry-After"] == "2"
    assert "no longer available" not in page and "Try again" in page
    assert f'href="{client.base}/story/{sid}"' in page
    status, _, queue = client.request("GET", "/queue")
    assert status == 200 and "1 draft could not be read just now" in queue
    assert "role=alert" in queue and f'href="{client.base}/queue">Try again' in queue
    assert "TEMPORARILY_UNREADABLE" in queue


FILES = [
    ("link", "story-link.json"),
    *(("brief", name) for name in ("brief.json", "brief.md", "bundle-record.json")),
    *(
        ("draft", name)
        for name in (
            "brief.json",
            "draft.txt",
            "response.json",
            "assertion-map.json",
            "review.md",
            "bundle-record.json",
        )
    ),
]


@pytest.mark.parametrize("kind, name", FILES)
def test_a_locked_file_is_a_temporary_error_never_another_draft(work, serve, kind, name):
    client = serve(work.desk())
    with held(work.path(kind) / name):
        shows_a_temporary_error(client, work.sid)
    assert open_link(client, work.sid) == f"/story/{work.sid}"  # released: the same draft
    assert client.request("GET", f"/story/{work.sid}")[0] == 200


@pytest.mark.parametrize("kind", ["link", "brief", "draft"])
def test_a_locked_directory_is_a_temporary_error(work, serve, kind):
    client = serve(work.desk())
    with held(work.path(kind)):
        shows_a_temporary_error(client, work.sid)
    assert client.request("GET", f"/story/{work.sid}")[0] == 200


def test_a_locked_repair_record_is_a_temporary_error(work, serve):
    client = serve(work.desk())
    record = work.path("repair") / "repair.json"
    record.parent.mkdir()
    record.write_text("{}", "utf-8")
    with held(record):
        shows_a_temporary_error(client, work.sid)
    # Readable again, it is simply not a valid record: a real refusal, so it falls back.
    assert open_link(client, work.sid) == "/queue?notice=gone"


def test_a_locked_revision_is_a_temporary_error(work, serve):
    client = serve(work.desk())
    page = client.request("GET", f"/story/{work.sid}")[2]
    seq = page.split("name=seq value=", 1)[1].split(">", 1)[0]
    texts = {"seg-S01": "A screenshot proves capture, and nothing about which scene was shown."}
    fields = {f"seg-{x['id']}": x["text"] for x in SEGMENTS} | texts
    status, _, text = client.post(f"/story/{work.sid}/edit", seq=seq, action="save", **fields)
    assert status == 303, text
    (revision,) = work.drafts.glob(f"{work.sid}-review-*")
    with held(revision / "draft.txt"):
        shows_a_temporary_error(client, work.sid)
    assert client.request("GET", f"/story/{work.sid}")[0] == 200


@pytest.mark.parametrize("error", [OSError, TimeoutError])
def test_a_path_that_cannot_be_looked_at_is_a_temporary_error(work, serve, monkeypatch, error):
    client = serve(work.desk())
    real = os.lstat

    def broken(path, *args, **kwargs):
        if str(path) == str(work.path("link")):
            raise error
        return real(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", broken)
        shows_a_temporary_error_for_the_link_directory(client, work.sid)
    assert client.request("GET", f"/story/{work.sid}")[0] == 200


def shows_a_temporary_error_for_the_link_directory(client, sid):
    assert open_link(client, sid) == f"/story/{sid}"
    status, _, page = client.request("GET", f"/story/{sid}")
    assert status == 503 and "Try again" in page and "no longer available" not in page


def test_a_missing_drafts_folder_does_not_say_the_draft_is_gone(work, serve):
    """A drive that is not there, say: nothing about this draft is confirmed."""
    client = serve(work.desk())
    away = work.drafts.with_name("drafts-away")
    work.drafts.rename(away)
    try:
        assert open_link(client, work.sid) == f"/story/{work.sid}"
        page = client.request("GET", f"/story/{work.sid}")[2]
        assert "Draft unavailable" in page and "no longer available" not in page
    finally:
        away.rename(work.drafts)


@pytest.mark.parametrize("kind", ["link", "brief", "draft"])
def test_a_confirmed_missing_file_still_falls_back(work, serve, kind):
    client = serve(work.desk())
    victim = next(work.path(kind).iterdir())
    with held(victim):
        shows_a_temporary_error(client, work.sid)
    victim.unlink()
    assert open_link(client, work.sid) == "/queue?notice=gone"


@pytest.mark.parametrize("kind", ["brief", "draft"])
def test_a_confirmed_missing_bundle_still_falls_back(work, serve, kind):
    client = serve(work.desk())
    with held(work.path(kind)):
        shows_a_temporary_error(client, work.sid)
    work.path(kind).rename(work.path(kind).with_name("elsewhere"))
    assert open_link(client, work.sid) == "/queue?notice=gone"


def test_a_link_file_deleted_while_it_is_being_read_still_falls_back(work, serve, monkeypatch):
    client = serve(work.desk())
    link, real = work.path("link") / "story-link.json", os.stat
    with held(link):
        shows_a_temporary_error(client, work.sid)

    def vanished(path, *args, **kwargs):
        if str(path) == str(link):
            raise FileNotFoundError
        return real(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", vanished)
        assert open_link(client, work.sid) == "/queue?notice=gone"


def test_an_action_on_a_locked_draft_records_nothing(work, serve):
    client = serve(work.desk())
    page = client.request("GET", f"/story/{work.sid}")[2]
    seq = page.split("name=seq value=", 1)[1].split(">", 1)[0]
    with held(work.path("draft") / "draft.txt"):
        status, _, page = client.post(
            f"/story/{work.sid}/reject", seq=seq, typed=reject_phrase(work.sid)
        )
        assert status == 503 and "Try again" in page
    assert work.desk().item(work.sid).state == ReviewState.UNAPPROVED


# --- stopping (second review, N1 and N2) ---------------------------------------------------------


@pytest.mark.parametrize("where", ["closing", "socket"])
def test_a_second_ctrl_c_at_any_moment_of_stopping_is_noticed(work, monkeypatch, where):
    held_page = Held(work.desk(), monkeypatch)
    server = held_page.server
    server.shutdown()

    def pressed(*_args):
        raise KeyboardInterrupt

    if where == "closing":
        monkeypatch.setattr(server.closing, "set", pressed)
    else:
        monkeypatch.setattr(http.server.ThreadingHTTPServer, "server_close", pressed)
    with pytest.raises(KeyboardInterrupt):
        server.server_close()
    assert server.abandoned
    monkeypatch.undo()
    held_page.release.set()


def test_a_ctrl_c_after_the_action_ended_is_not_an_abandoned_action(work, monkeypatch):
    server = ReviewServer(work.desk(), 0)

    def pressed():
        raise KeyboardInterrupt

    monkeypatch.setattr(server, "wait_for_replies", pressed)
    with pytest.raises(KeyboardInterrupt):
        server.server_close()
    assert not server.abandoned


class Unread:
    """Answers wait in the server until released, as when nobody reads them. (A large page would
    not do: Windows takes a whole send into its own memory.) `seconds`: then the send times out."""

    def __init__(self, monkeypatch, seconds=20):
        self.sending, self.release = threading.Event(), threading.Event()
        outer, real = self, server_module._Handler.setup

        class Slow:
            def __init__(self, sock):
                self.sock = sock

            def sendall(self, data):
                outer.sending.set()
                if not outer.release.wait(seconds):
                    raise TimeoutError
                self.sock.sendall(data)

            def __getattr__(self, name):
                return getattr(self.sock, name)

        def setup(handler):
            real(handler)
            handler.connection = Slow(handler.connection)

        monkeypatch.setattr(server_module._Handler, "setup", setup)


def running_page(work):
    server = ReviewServer(work.desk(), 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = Client(server)
    client.sign_in()
    return server, client


def closing_of(server):
    def close():
        server.shutdown()
        server.server_close()

    return Held.start(close)


def test_stopping_waits_until_the_reply_is_sent(work, monkeypatch):
    server, client = running_page(work)
    unread, answers = Unread(monkeypatch), []
    Held.start(lambda: answers.append(client.request("GET", "/")[0]))
    assert unread.sending.wait(5)
    closing = closing_of(server)
    closing.join(2)
    waited = closing.is_alive()
    unread.release.set()
    closing.join(5)
    time.sleep(0.3)
    assert waited, "server_close returned before the answer was sent"
    assert not closing.is_alive() and answers == [200]


def test_a_reader_that_never_reads_cannot_hold_up_the_stop(work, monkeypatch):
    monkeypatch.setattr(server_module, "REPLY_SECONDS", 1.5, raising=False)
    server, client = running_page(work)
    unread = Unread(monkeypatch)
    Held.start(lambda: client.request("GET", "/"))
    assert unread.sending.wait(5)
    closing = closing_of(server)
    closing.join(0.8)
    waited = closing.is_alive()
    closing.join(5)
    ended = not closing.is_alive()
    unread.release.set()
    assert waited and ended


# --- the connection cap and the launcher (second review, N3) -------------------------------------


def test_the_handler_is_answered_while_every_connection_is_taken(work, serve, monkeypatch):
    monkeypatch.setattr(server_module, "MAX_CONNECTIONS", 3)
    client = serve(work.desk())
    time.sleep(0.2)
    idle = [raw(client) for _ in range(20)]  # all of them, and more than any reserve
    try:
        time.sleep(0.2)
        started = time.monotonic()
        status, headers, _ = client.grant("ticket", client.key)
        assert status == 200 and time.monotonic() - started < 2.5  # the handler waits 3 s
        assert headers["X-Shipyap-Page"] == f"pros_review_{client.server.server_port}"
        # Nothing else gets in this way, signed in or not.
        status, _, page = client.request("GET", "/")
        assert status == 503 and work.sid not in page
        assert client.request("GET", f"/story/{work.sid}")[0] == 503
        status, _, _ = client.post(
            f"/story/{work.sid}/reject", seq="0", typed=reject_phrase(work.sid)
        )
        assert status == 503
        assert work.desk().item(work.sid).state == ReviewState.UNAPPROVED
        assert client.grant("ticket", "x" * 43)[0] == 403
    finally:
        for sock in idle:
            sock.close()
    time.sleep(0.5)
    assert client.request("GET", "/")[0] == 200


def test_a_reserved_call_is_not_cut_off_for_the_next_one(work, serve, monkeypatch):
    """The oldest makes room: a launcher's call that just arrived outlives older idle ones."""
    client = serve(work.desk())
    time.sleep(0.2)
    # One connection, but only after signing in: that takes two, and the first one's thread may
    # not have left yet when the second arrives.
    client.server._slots = threading.BoundedSemaphore(1)
    idle = [raw(client) for _ in range(1 + server_module.RESERVED)]
    time.sleep(0.2)
    with raw(client) as call:
        time.sleep(0.2)
        idle.append(raw(client))
        time.sleep(0.4)  # whoever was told to leave has left
        body = f"secret={client.key}".encode()
        call.sendall(
            f"POST {client.base}/ticket HTTP/1.1\r\nHost: {HOST}:{client.server.server_port}\r\n"
            "Content-Type: application/x-www-form-urlencoded\r\n"
            f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        assert call.recv(4096).startswith(b"HTTP/1.0 200")
    for sock in idle:
        sock.close()


def test_the_launcher_gets_its_key_while_every_connection_is_taken(work, monkeypatch):
    monkeypatch.setattr(server_module, "MAX_CONNECTIONS", 3)
    server = ReviewServer(work.desk(), 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = Client(server)
    idle = [raw(client) for _ in range(20)]
    try:
        time.sleep(0.2)
        status, _, key = client.grant("key", urlsplit(server.start_url).query[6:])
        assert status == 200 and client.grant("ticket", key)[0] == 200
    finally:
        for sock in idle:
            sock.close()
        server.shutdown()
        server.server_close()


def test_the_reserved_connections_are_few_and_short(work, serve, monkeypatch):
    monkeypatch.setattr(server_module, "MAX_CONNECTIONS", 3)
    client = serve(work.desk())
    time.sleep(0.2)
    before = threading.active_count()
    idle = [raw(client) for _ in range(40)]
    try:
        assert len(client.server._reserved) <= server_module.RESERVED_LIMIT
        time.sleep(0.5)
        assert threading.active_count() - before <= 3 + server_module.RESERVED + 1
        with raw(client) as late:
            late.settimeout(server_module.RESERVE_SECONDS + 1)
            started = time.monotonic()
            assert late.recv(1) == b""
            assert time.monotonic() - started < server_module.RESERVE_SECONDS + 0.7
    finally:
        for sock in idle:
            sock.close()


# --- mutants that survived the second review (N4) ------------------------------------------------


def test_every_kind_of_answer_keeps_the_path_out_of_referrers(work, serve):
    client = serve(work.desk())
    link = client.link()
    with held(work.path("draft") / "draft.txt"):
        answers = {"temporary": client.request("GET", f"/story/{work.sid}")}
    answers |= {
        "sign-in": client.request("GET", link),
        "used": client.request("GET", link),
        "queue": client.request("GET", "/"),
        "story": client.request("GET", f"/story/{work.sid}"),
        "open": client.request("GET", f"/open/{work.sid}"),
        "missing": client.request("GET", "/nothing"),
        "outside": client.request("GET", "/elsewhere", raw=True),
        "host": client.request("GET", "/", host="evil.example"),
        "ticket": client.grant("ticket", client.key),
        "refused": client.grant("ticket", "x" * 43),
        "post": client.post(f"/story/{work.sid}/reject", seq="x"),
    }
    for name, (_, headers, _) in answers.items():
        assert headers["Referrer-Policy"] == "no-referrer", name
        assert headers["Cache-Control"] == "no-store", name
    assert answers["temporary"][0] == 503


def test_an_answer_nobody_reads_does_not_hold_the_lock(work, serve, monkeypatch):
    client = serve(work.desk())
    with monkeypatch.context() as patch:
        unread = Unread(patch)
        Held.start(lambda: client.request("GET", "/"))
        assert unread.sending.wait(5)
    started = time.monotonic()
    try:
        assert not client.server.lock.locked()
        assert client.request("GET", "/")[0] == 200
        assert time.monotonic() - started < 5
        assert client.server.replying, "the answer was not waiting for its reader"
    finally:
        unread.release.set()


class Recorder:
    """The server's lock, noting how it is asked for."""

    def __init__(self, lock):
        self.lock, self.asked = lock, []

    def acquire(self, blocking=True, timeout=-1):
        self.asked.append((blocking, timeout))
        return self.lock.acquire(blocking, timeout)

    def locked(self):
        return self.lock.locked()


def test_stopping_never_asks_for_the_lock_without_a_time_limit(work, monkeypatch):
    """On Windows an untimed acquire cannot be interrupted, so a second Ctrl+C would do nothing."""
    monkeypatch.setattr(server_module, "CLOSE_NOTE_SECONDS", 0.1)
    page = Held(work.desk(), monkeypatch)
    page.server.shutdown()
    recorder = page.server.lock = Recorder(page.server.lock)
    closing = page.start(page.server.server_close)
    time.sleep(1)
    page.release.set()
    closing.join(10)
    assert not closing.is_alive() and len(recorder.asked) >= 3
    assert all(not blocking or 0 <= timeout <= 1 for blocking, timeout in recorder.asked)
    assert page.server.replying == set()


@pytest.mark.parametrize("name", ["key", "ticket"])
def test_a_stopping_page_gives_out_nothing(work, name):
    server = ReviewServer(work.desk(), 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = Client(server)
    link = urlsplit(server.start_url).query.removeprefix("token=")
    try:
        key = client.grant("key", link)[2] if name == "ticket" else None
        server.closing.set()
        status, headers, body = client.grant(name, key or link)
        assert status == 403 and server_module.PAGE_HEADER not in headers
        assert not server._tickets and (key is None or key not in body)
        assert name == "ticket" or server._key is None
        assert server.replying == set()
    finally:
        server.shutdown()
        server.server_close()
