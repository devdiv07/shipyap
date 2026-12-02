"""The independent review of PR #33: the gate fails closed while the repo records cannot be read,
a page that cannot read a draft never says what it does not know, and a stop or a retry is only
announced when it is true. Windows holds and denies real files. Loopback only."""

import ast
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from html import unescape
from pathlib import Path

import pytest
from publication_fake import CHANNEL, DUE, NOW, channel_reply, create_error, create_ok
from stories_fake import make_snapshot
from test_approval_gate import PlanWork
from test_review import X_CHANNEL, ScriptedPublisher, Work, approve_both, approve_current, texts
from test_review import serve as serve
from test_review_links import Held, held, open_link
from test_review_ux import confirm, sheet

from shipyap.automation.initialise import initialise
from shipyap.automation.review import serve as review_command
from shipyap.automation.review import waiting
from shipyap.publication import buffer
from shipyap.publication.approval import confirmation_phrase
from shipyap.publication.errors import PublicationError, PublicationErrorCode
from shipyap.publication.ledger import Ledger
from shipyap.publication.service import load_candidate
from shipyap.review import server as server_module
from shipyap.review.server import ReviewServer
from shipyap.review.service import (
    Refusal,
    ReviewDesk,
    ReviewError,
    ReviewState,
    reject_phrase,
    schedule_phrase,
)

TRY_AGAIN = "could not check against the repo records, try again"
DEVIATION = "snapshot/evidence/DEVIATION_001.md"
SNAPSHOT_PARTS = [DEVIATION, "manifest.json", "ingestion-record.json", "snapshot/evidence", "."]


@pytest.fixture
def work(tmp_path):
    return Work(tmp_path)


@pytest.fixture
def plan(tmp_path):
    return PlanWork(tmp_path)


@pytest.fixture
def clean(tmp_path):
    """A draft nothing blocks, and a second configured snapshot of the same revision."""
    work = Work(tmp_path)
    work.other = make_snapshot(tmp_path, "other")
    return work


def both(work, **kwargs) -> ReviewDesk:
    kwargs.setdefault("fact_checks", work.desk().fact_checks)
    snapshots = (work.snapshot, work.other)
    return ReviewDesk(work.drafts, work.backlog, work.ledger, snapshots, **kwargs)


@contextmanager
def denied(path: Path):
    """The account really has no permission to read `path`."""
    if sys.platform != "win32":
        mode = path.stat().st_mode
        path.chmod(0)
        try:
            yield
        finally:
            path.chmod(mode)
        return

    def icacls(*args):
        subprocess.run(["icacls", str(path), *args], check=True, capture_output=True)

    icacls("/deny", "*S-1-1-0:(RD)")
    try:
        with pytest.raises(PermissionError):
            path.read_bytes()
        yield
    finally:
        icacls("/remove:d", "*S-1-1-0")


def code_of(call, *args, **kwargs):
    with pytest.raises((ReviewError, PublicationError)) as raised:
        call(*args, **kwargs)
    return raised.value.code


def approve_by_hand(desk, work):
    """Approve itself, whatever its sheet said."""
    candidate = load_candidate(work.path("draft"), CHANNEL, DUE, NOW, story_id=work.sid)
    typed = confirmation_phrase(candidate.approval_id)
    return desk.approve(work.sid, CHANNEL, DUE, typed, 0, NOW)


def ask_for_sheet(client, sid):
    return client.post(f"/story/{sid}/sheet", seq="0", channel_id=CHANNEL, due_at=DUE)


def plain(page: str) -> str:
    return unescape(page).lower()


# --- 1. the gate fails closed --------------------------------------------------------------------


@pytest.mark.parametrize("part", SNAPSHOT_PARTS)
def test_an_outdated_draft_is_not_approvable_while_or_after_the_records_are_locked(
    plan, serve, part
):
    desk = plan.desk()
    client = serve(desk)
    with held(plan.records / part):
        status, _, page = client.request("GET", f"/story/{plan.sid}")
        assert status == 200 and TRY_AGAIN in plain(page)
        assert "<button disabled" in page and f'{client.base}/story/{plan.sid}">Try again' in page
        status, _, page = ask_for_sheet(client, plan.sid)
        assert status == 409 and TRY_AGAIN in plain(page) and "Approve this exact" not in page
        assert code_of(approve_by_hand, desk, plan) == "RECORDS_UNREADABLE"
    # Released: the record is read again, and the draft is OUTDATED, not approvable.
    gate = desk.gate(desk.item(plan.sid))
    assert [n.code for s in gate.blocked() for n in s.blocks] == ["OUTDATED"]
    status, _, page = ask_for_sheet(client, plan.sid)
    assert status == 409 and TRY_AGAIN not in plain(page) and "A later record supersedes" in page
    with Ledger.open(plan.ledger, create=False) as ledger:
        assert ledger.review_decisions(plan.sid) == []


def test_any_configured_snapshot_counts_and_approval_works_again_after_it(clean, serve):
    desk = both(clean)
    client = serve(desk)
    with held(clean.other / "manifest.json"):
        assert code_of(desk.approval_candidate, clean.sid, CHANNEL, DUE, NOW) == (
            "RECORDS_UNREADABLE"
        )
        assert ask_for_sheet(client, clean.sid)[0] == 409
    assert confirm(client, clean.sid, sheet(client, clean.sid))[0] == 303
    assert desk.item(clean.sid).state == ReviewState.APPROVED


def test_a_failed_read_is_never_kept_and_a_verified_one_is(clean):
    desk = both(clean)
    with held(clean.other / "manifest.json"):
        desk.gate(desk.item(clean.sid))
        assert set(desk._verified) == {clean.snapshot}
    assert desk.gate(desk.item(clean.sid)).approvable
    with held(clean.other / "manifest.json"):  # its verified content is known
        assert desk.gate(desk.item(clean.sid)).approvable


def test_schedule_is_blocked_and_sends_nothing(clean, serve):
    approval, decision = approve_current(clean.desk(), clean.sid)
    publisher = ScriptedPublisher(channel_reply(), create_ok())
    client = serve(both(clean), scheduler=publisher)
    fields = {
        "seq": str(decision.seq),
        "approval_id": approval.approval_id,
        "typed": schedule_phrase(approval.approval_id),
    }
    with held(clean.other / "manifest.json"):
        page = client.request("GET", f"/story/{clean.sid}")[2]
        assert TRY_AGAIN in plain(page) and "/schedule#schedule" not in page
        status, _, page = client.post(f"/story/{clean.sid}/schedule", **fields)
        assert status == 409 and TRY_AGAIN in plain(page)
        assert publisher.built == 0 and publisher.transport.bodies == []
    assert client.post(f"/story/{clean.sid}/schedule", **fields)[0] == 303
    assert len(publisher.creates()) == 1


def test_the_x_post_alone_is_blocked_too(clean, serve):
    x = {"x_channel_id": X_CHANNEL}
    desk = both(clean, **x)
    approval, decision = approve_both(desk, clean.sid)
    phrase = schedule_phrase(approval.approval_id)
    # LinkedIn is accepted; the X channel turns out to be no X channel, so X is not sent.
    first = ScriptedPublisher(channel_reply(), create_ok(), channel_reply(service="linkedin"))
    with pytest.raises(PublicationError):
        desk.schedule(clean.sid, approval.approval_id, phrase, decision.seq, first, NOW)
    again = ScriptedPublisher()
    client = serve(both(clean, **x), scheduler=again)
    assert "Send the X post" in client.request("GET", f"/story/{clean.sid}")[2]
    client = serve(both(clean, **x), scheduler=again)
    with held(clean.other / "manifest.json"):
        page = client.request("GET", f"/story/{clean.sid}")[2]
        assert "Send the X post" not in page and TRY_AGAIN in plain(page)
        fields = {"approval_id": approval.approval_id, "typed": phrase}
        status, _, page = client.post(
            f"/story/{clean.sid}/schedule", seq=str(decision.seq), **fields
        )
        assert status == 409 and TRY_AGAIN in plain(page)
    assert again.built == 0


def test_the_queue_still_lists_a_draft_that_only_could_not_be_compared(clean, serve):
    desk = both(clean)
    client = serve(desk)
    with held(clean.other / "manifest.json"):
        items, refused = desk.queue()
        assert [i.story.story_id for i in items] == [clean.sid] and refused == []
        assert not desk.gate(items[0]).approvable
        assert "Needs attention" in client.request("GET", "/queue")[2]


def test_a_draft_with_a_block_of_its_own_stays_held_back(plan):
    desk = plan.desk()
    with held(plan.snapshot / "manifest.json"):
        items, refused = desk.queue()
        codes = {n.code for n in desk.gate(desk.item(plan.sid)).document_blocks}
    assert codes == {"RECORDS_UNREADABLE"}
    assert items == [] and [r.reason for r in refused] == [Refusal.HELD_BACK]


@pytest.mark.parametrize("damage", ["missing", "changed", "extra"])
def test_a_missing_or_damaged_snapshot_blocks_and_says_so(plan, damage):
    desk = plan.desk()
    if damage == "missing":
        shutil.rmtree(plan.records)
    elif damage == "changed":
        (plan.records / DEVIATION).write_bytes(b"cut")
    else:
        (plan.records / "extra.txt").write_bytes(b"x")
    with pytest.raises(ReviewError, match="missing, damaged or incomplete") as raised:
        desk.approval_candidate(plan.sid, CHANNEL, DUE, NOW)
    assert raised.value.code == "RECORDS_DAMAGED" and "try again" not in str(raised.value)


def test_a_snapshot_the_account_may_not_read_says_so(plan, serve):
    desk = plan.desk()
    client = serve(desk)
    with denied(plan.records / DEVIATION):
        assert code_of(approve_by_hand, desk, plan) == "RECORDS_DENIED"
        page = client.request("GET", f"/story/{plan.sid}")[2]
        assert "permission denied" in plain(page) and ">Try again<" not in page
    assert code_of(approve_by_hand, desk, plan) == "APPROVAL_BLOCKED"


def test_a_complete_snapshot_that_is_not_text_still_blocks_nothing(clean, tmp_path):
    """Unchanged: it was read; no brief is ever made from one."""
    clean.other = make_snapshot(tmp_path, "binary", files={"data.bin": b"\xff\xfe\x00"})
    desk = both(clean)
    with held(clean.other / "manifest.json"):  # which one it is, is unknown while locked
        assert not desk.gate(desk.item(clean.sid)).approvable
    assert desk.gate(desk.item(clean.sid)).approvable


def test_an_unfinished_staging_folder_is_not_a_snapshot(tmp_path, monkeypatch):
    cfg = initialise(tmp_path / "ws", "sample-owner/retry-lab")
    cfg.snapshots.mkdir(parents=True, exist_ok=True)
    (cfg.snapshots / ".s.partial-0123456789abcdef").mkdir()
    (cfg.snapshots / "real").mkdir()
    found = []
    real = ReviewDesk.__init__

    def init(self, drafts, backlog, ledger, snapshots, **kwargs):
        found.append([p.name for p in snapshots])
        real(self, drafts, backlog, ledger, snapshots, **kwargs)

    def stop(_server):
        raise KeyboardInterrupt

    monkeypatch.setattr(ReviewDesk, "__init__", init)
    monkeypatch.setattr(ReviewServer, "serve_forever", stop)
    monkeypatch.setattr(buffer, "publishing_enabled", lambda: False)
    assert review_command(cfg.workspace_root / "pros.toml", 0) == 0
    waiting(cfg)
    assert found == [["real"], ["real"]]


# --- 2. what a page that cannot be read says ------------------------------------------------------


class LockAfter:
    """Once `method` of the desk has returned or raised, the draft cannot be read."""

    def __init__(self, desk, monkeypatch, method, path):
        self.lock = held(path)
        self.locked = False
        real = getattr(desk, method)

        def call(*args, **kwargs):
            try:
                return real(*args, **kwargs)
            finally:
                if not self.locked:
                    self.locked = True
                    self.lock.__enter__()

        monkeypatch.setattr(desk, method, call)
        self.undo = lambda: monkeypatch.setattr(desk, method, real)

    def release(self):
        if self.locked:
            self.undo()
            self.lock.__exit__(None, None, None)
            self.locked = False


@pytest.fixture
def lock_after(monkeypatch):
    made = []

    def start(desk, method, path):
        made.append(LockAfter(desk, monkeypatch, method, path))
        return made[-1]

    yield start
    for each in made:
        each.release()


EDIT = {f"seg-{k}": v for k, v in texts(S01="A saved synthetic edit.").items()}
ACTIONS = {"approve": "approve", "edit": "save_edit", "reject": "reject", "schedule": "schedule"}
SAID = {
    "approve": "Already recorded: your approval",
    "edit": "Already recorded: your edit of this draft was saved",
    "reject": "Already recorded: your rejection",
    "schedule": "Already recorded: the request to Buffer for this draft was made (outcome: ACCEPTED)",
}


def prepare(client, work, action):
    """Everything up to the last click, which is returned."""
    path = f"/story/{work.sid}/{action}"
    if action == "approve":
        key = sheet(client, work.sid)
        return lambda: confirm(client, work.sid, key)
    if action == "reject":
        return lambda: client.post(path, seq="0", typed=reject_phrase(work.sid))
    if action == "edit":
        return lambda: client.post(path, seq="0", action="save", **EDIT)
    approval, decision = approve_current(work.desk(), work.sid)
    return lambda: client.post(
        path,
        seq=str(decision.seq),
        approval_id=approval.approval_id,
        typed=schedule_phrase(approval.approval_id),
    )


@pytest.mark.parametrize("action", ACTIONS)
def test_after_a_committed_action_a_locked_file_never_says_nothing_changed(
    work, serve, lock_after, action
):
    desk = work.desk()
    client = serve(desk, scheduler=ScriptedPublisher(channel_reply(), create_ok()))
    click = prepare(client, work, action)
    lock = lock_after(desk, ACTIONS[action], work.path("draft") / "draft.txt")
    status, headers, _ = click()
    assert status == 303
    path = headers["Location"].split("#")[0]
    for _ in range(2):  # also when the owner tries again
        status, _, page = client.request("GET", path)
        assert status == 503
        assert "Nothing was changed" not in page and SAID[action] in unescape(page)
    lock.release()
    assert client.request("GET", path)[0] == 200
    with held(work.path("draft") / "draft.txt"):  # shown meanwhile: no longer news
        assert "Already recorded" not in client.request("GET", path)[2]


def test_a_page_read_never_says_nothing_was_changed(work, serve):
    client = serve(work.desk())
    with held(work.path("draft") / "draft.txt"):
        for path in (f"/story/{work.sid}", "/queue"):
            page = client.request("GET", path)[2]
            assert "Nothing was changed" not in page and "Already recorded" not in page


@pytest.mark.parametrize("action", ["approve", "edit", "reject"])
def test_the_eval_case_message_survives_a_locked_file(work, serve, lock_after, tmp_path, action):
    occupied = tmp_path / "occupied"
    occupied.write_bytes(b"x")
    desk = work.desk()
    desk.eval_cases = occupied
    client = serve(desk)
    click = prepare(client, work, action)
    lock = lock_after(desk, ACTIONS[action], work.path("draft") / "draft.txt")
    status, _, page = click()
    assert status == 503 and "the decision was recorded, but its eval case" in page
    assert SAID[action] in page and "Nothing was changed" not in page
    lock.release()
    assert work.desk().item(work.sid).seq == 1
    if action == "approve":  # the same click again is a receipt, never a second approval
        status, _, page = click()
        assert status == 200 and "Your change was recorded" in page
        assert work.desk().item(work.sid).seq == 1


@pytest.mark.parametrize("action", ["edit", "reject", "sheet", "schedule"])
def test_a_failed_actions_own_error_survives_a_locked_file(
    work, serve, lock_after, monkeypatch, action
):
    desk = work.desk()

    def lost(_sid):
        raise PublicationError(PublicationErrorCode.LEDGER_UNUSABLE)

    monkeypatch.setattr(desk, "submissions", lost, raising=False)  # nothing was asked for
    publisher = ScriptedPublisher()
    client = serve(desk, scheduler=publisher)
    wrong, error = {
        "edit": ({"action": "save", **EDIT, "seg-S01": " x"}, "EDIT_INVALID"),
        "reject": ({"typed": "no"}, "REJECT_NOT_CONFIRMED"),
        "sheet": ({"channel_id": "bad", "due_at": DUE}, "CHANNEL_INVALID"),
        "schedule": ({"approval_id": "x", "typed": "no"}, "NOT_APPROVED"),
    }[action]
    method = {**ACTIONS, "sheet": "approval_candidate"}[action]
    lock_after(desk, method, work.path("draft") / "draft.txt")
    status, _, page = client.post(f"/story/{work.sid}/{action}", seq="0", **wrong)
    assert status == 503 and error in page
    assert "Already recorded" not in page and "may have been made" not in page
    assert publisher.built == 0


@pytest.mark.parametrize("case", ["second_refused", "ledger_lost"])
def test_a_request_made_before_the_failure_is_said(work, serve, lock_after, monkeypatch, case):
    desk = work.desk()
    client = serve(desk, scheduler=ScriptedPublisher(channel_reply(), create_ok()))
    click = prepare(client, work, "schedule")
    real = desk.schedule

    def lost(_sid):
        raise PublicationError(PublicationErrorCode.LEDGER_UNUSABLE)

    def fails_late(*args):
        real(*args)
        if case == "ledger_lost":
            monkeypatch.setattr(desk, "submissions", lost, raising=False)
        raise PublicationError(PublicationErrorCode.LEAD_NOT_ACCEPTED)

    monkeypatch.setattr(desk, "schedule", fails_late)
    lock_after(desk, "schedule", work.path("draft") / "draft.txt")
    status, _, page = click()
    assert status == 503 and "LEAD_NOT_ACCEPTED" in page
    expected = SAID["schedule"] if case == "second_refused" else "Check Buffer"
    assert expected in unescape(page)


def test_a_refused_request_says_its_outcome(work, serve, lock_after):
    desk = work.desk()
    client = serve(
        desk, scheduler=ScriptedPublisher(channel_reply(), create_error("InvalidInputError"))
    )
    click = prepare(client, work, "schedule")
    lock_after(desk, "schedule", work.path("draft") / "draft.txt")
    path = click()[1]["Location"].split("#")[0]
    assert "(outcome: REJECTED)" in client.request("GET", path)[2]


def test_a_defect_after_a_committed_action_says_it_too(work, serve, monkeypatch):
    desk = work.desk()
    client = serve(desk)
    path = prepare(client, work, "reject")()[1]["Location"].split("#")[0]

    def broken(_item):
        raise PublicationError(PublicationErrorCode.LEDGER_UNUSABLE)

    monkeypatch.setattr(desk, "x_state", broken)
    status, _, page = client.request("GET", path)
    assert status == 500 and SAID["reject"] in page


# --- 3. nits -------------------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["closing", "socket", "closed"])
def test_a_second_ctrl_c_on_an_idle_page_says_nothing_about_buffer(work, monkeypatch, where):
    server = ReviewServer(work.desk(), 0)

    def pressed(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        if where == "closing":
            patch.setattr(server.closing, "set", pressed)
        else:
            if where == "closed":
                server.server_close()  # stopped already; then pressed once more
            patch.setattr(server_module.ThreadingHTTPServer, "server_close", pressed)
        with pytest.raises(KeyboardInterrupt):
            server.server_close()
    server.socket.close()
    assert not server.abandoned
    assert server.lock.locked()  # and nothing can start any more


def test_the_stopping_answer_asks_for_no_retry(work, monkeypatch):
    page = Held(work.desk(), monkeypatch)
    answers = []
    queued = page.start(lambda: answers.append(page.client.request("GET", f"/story/{work.sid}")))
    time.sleep(0.5)  # it is waiting for the lock
    closing = page.start(page.close)
    assert page.server.closing.wait(5)
    page.release.set()
    closing.join(10)
    queued.join(5)
    ((status, headers, text),) = answers
    assert status == 503 and "Stopping" in text and "Retry-After" not in headers


@pytest.mark.parametrize(
    "kind, name", [("link", "story-link.json"), ("brief", "brief.json"), ("draft", "draft.txt")]
)
def test_a_draft_the_account_may_not_read_says_so(work, serve, kind, name):
    client = serve(work.desk())
    with denied(work.path(kind) / name):
        assert open_link(client, work.sid) == f"/story/{work.sid}"  # still never another draft
        status, headers, page = client.request("GET", f"/story/{work.sid}")
        assert status == 409 and "Retry-After" not in headers
        assert "permission denied" in page and ">Try again<" not in page
        assert "another program" not in page
        queue = client.request("GET", "/queue")[2]
        assert "1 draft cannot be read: permission denied" in queue and "Try again" not in queue
    assert client.request("GET", f"/story/{work.sid}")[0] == 200


def test_a_repair_record_the_account_may_not_read_says_so(work):
    record = work.path("repair") / "repair.json"
    record.parent.mkdir()
    record.write_text("{}", "utf-8")
    with denied(record):
        assert code_of(work.desk().item, work.sid) == "PERMISSION_DENIED"


def network_gone(code):
    """What Windows raises for a network path that is gone: a FileNotFoundError."""
    if sys.platform == "win32":
        exc = OSError(None, "gone", "x", code)
    else:
        exc = FileNotFoundError(2, "gone", "x")
        exc.winerror = code
    assert isinstance(exc, FileNotFoundError) and exc.winerror == code
    return exc


@pytest.mark.parametrize("code", [53, 67])
@pytest.mark.parametrize("what", ["link", "file", "brief", "draft", "repair", "drafts"])
def test_a_network_path_that_is_gone_is_temporary_not_missing(work, serve, monkeypatch, code, what):
    desk = work.desk()
    client = serve(desk)
    base = work.drafts if what == "drafts" else work.path(what)
    if what == "file":
        base = work.path("link") / "story-link.json"

    def gone(real):
        def call(path=".", *args, **kwargs):
            named = Path(path) if isinstance(path, (str, os.PathLike)) else None
            if named is not None and (named == base or base in named.parents):
                raise network_gone(code)
            return real(path, *args, **kwargs)

        return call

    with monkeypatch.context() as patch:
        for name in ("lstat", "stat", "scandir"):
            patch.setattr(os, name, gone(getattr(os, name)))
        assert code_of(desk.item, work.sid) == "TEMPORARILY_UNREADABLE"
        assert open_link(client, work.sid) == f"/story/{work.sid}"
        status, headers, _ = client.request("GET", f"/story/{work.sid}")
        assert status == 503 and headers["Retry-After"] == "2"
        status, _, page = client.request("GET", "/queue")
        assert status == (503 if what == "drafts" else 200)
        assert "Try again" in page and "existing real directory" not in page
    assert client.request("GET", f"/story/{work.sid}")[0] == 200


@pytest.mark.parametrize("code", [53, 67])
def test_records_on_a_network_path_that_is_gone_are_tried_again(clean, monkeypatch, code):
    desk = both(clean)
    real = os.scandir

    def gone(path=".", *args):
        if str(path) == str(clean.other):
            raise network_gone(code)
        return real(path, *args)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", gone)
        assert code_of(desk.approval_candidate, clean.sid, CHANNEL, DUE, NOW) == (
            "RECORDS_UNREADABLE"
        )
    approve_current(desk, clean.sid)


def test_the_windows_error_module_is_used_for_opening_only():
    src = Path(__file__).resolve().parents[1] / "src" / "shipyap"
    users, used = set(), set()
    for path in src.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import) and any(a.name == "_winapi" for a in node.names):
                assert all(a.asname is None for a in node.names)
                users.add(path.relative_to(src).as_posix())
            assert not (isinstance(node, ast.ImportFrom) and node.module == "_winapi")
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id == "_winapi":
                    used.add(node.attr)
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "CreateFile":
                # An ordinary read: existing file, shared, and no flag that skips permissions.
                assert [ast.literal_eval(a) for a in node.args[1:]] == [0x80000000, 7, 0, 3, 0, 0]
    assert users == {"evidence/snapshot.py"} and used == {"CreateFile", "CloseHandle"}
