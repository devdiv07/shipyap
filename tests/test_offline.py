"""A run that cannot reach GitHub for a while: quiet and retried, loud only after 3 failed runs
AND 24 hours (once), real errors always loud, and one capped run-history.txt line per pros run."""

import json
import re
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest
from plan_fake import answer_all
from test_automation import NOW, REPO, Github, Model, execute
from test_automation import work as automation_work  # noqa: F401  (fixture)
from test_plan_route import plan_config

from shipyap.automation import cli, engine
from shipyap.automation.state import State
from shipyap.ingestion.errors import RETRYABLE, IngestErrorCode, IngestionError
from shipyap.preferences.repositories import RepositoryPreferences

OTHER = "acme/other-research"
TEMPORARY = sorted(RETRYABLE)
LOUD = [IngestErrorCode.TLS_ERROR, IngestErrorCode.NOT_FOUND, IngestErrorCode.BLOB_DIGEST_MISMATCH]
OUTAGE = "Shipyap needs you|Shipyap hasn't reached GitHub since "


@pytest.fixture
def work(automation_work):  # noqa: F811  (the shared fixture, under this module's name)
    return automation_work


class Down(Github):
    """GitHub, with some repositories failing: {repository: error code}."""

    def __init__(self, codes):
        super().__init__()
        self.codes = codes

    def get(self, path, *args):
        for repo, code in self.codes.items():
            if f"/repos/{repo}/" in path:
                raise IngestionError(code)
        return super().get(path.replace(OTHER, REPO), *args)


def down(code=IngestErrorCode.NETWORK_ERROR):
    return Down({REPO: code})


def both(cfg):
    with RepositoryPreferences.open(cfg.preferences, create=False) as store:
        store.set_mode(OTHER, "occasional", NOW)


def step(cfg, github, hours=0, **kwargs):
    """One `pros run` and what it would show: the result and its notification lines."""
    now = NOW + timedelta(hours=hours)
    result = engine.run(cfg, github, model_factory=Model, now=now, **kwargs)
    cli._tell(cfg, result, [])
    return result, (cfg.workspace_root / "notify.txt").read_text("utf-8").splitlines()


def toasts(cfg, *runs):
    return [step(cfg, github, hours)[1] for github, hours in runs]


def history(cfg):
    return (cfg.workspace_root / "run-history.txt").read_text("utf-8").splitlines()


@pytest.mark.parametrize("code", TEMPORARY)
def test_a_temporary_github_failure_is_quiet_and_exits_0(work, monkeypatch, capsys, code):
    cfg, path = work
    monkeypatch.setattr(cli, "HttpsTransport", lambda limits: down(code))
    assert cli.main(["run", "--config", str(path)]) == 0
    assert (cfg.workspace_root / "notify.txt").read_text("utf-8") == ""
    last = (cfg.workspace_root / "last-run.txt").read_text("utf-8")
    assert f"{REPO}: {code}" in last and "retries" in last
    assert "needs you" not in last and "NEEDS_ATTENTION" not in last and "NO_CHANGES" not in last
    assert "GITHUB_RETRY_LATER" in capsys.readouterr().out
    state = State(cfg.state / "automation.sqlite")
    assert state.cursor(REPO) is None  # nothing is skipped: the next run reads the same evidence
    state.close()


def test_the_next_run_after_an_outage_reads_the_repository_as_usual(work):
    cfg, _ = work
    assert step(cfg, down())[1] == []
    result = execute(cfg, model=Model(), allow_paid=True)
    assert result.drafts_created == 1 and "GITHUB_RETRY_LATER" not in result.statuses


def test_three_failed_runs_past_24_hours_tell_once(work):
    cfg, _ = work
    shown = toasts(cfg, *((down(), h) for h in (0, 3, 24, 27, 48)))
    assert shown[0] == shown[1] == [] and shown[3] == shown[4] == []
    assert len(shown[2]) == 1 and shown[2][0].startswith(OUTAGE)
    assert REPO in shown[2][0] and "NETWORK_ERROR" in shown[2][0]
    assert NOW.strftime("%d %b") in shown[2][0]


@pytest.mark.parametrize("hours", [(0, 24), (0, 48), (0, 3, 6, 9, 12, 23.9)])
def test_fewer_than_three_runs_or_less_than_24_hours_stay_quiet(work, hours):
    cfg, _ = work
    assert toasts(cfg, *((down(), h) for h in hours)) == [[]] * len(hours)


def test_a_successful_check_ends_the_outage_and_a_new_one_counts_from_its_start(work):
    cfg, _ = work
    execute(cfg, model=Model(), allow_paid=True)
    steps = [(down(), 0), (down(), 3), (Github(), 6), (down(), 24), (down(), 27), (down(), 30)]
    assert toasts(cfg, *steps) == [[]] * 6
    assert toasts(cfg, (down(), 48))[0][0].startswith(OUTAGE)
    assert toasts(cfg, (Github(), 51), (down(), 54), (down(), 60)) == [[]] * 3
    assert toasts(cfg, (down(), 78))[0][0].startswith(OUTAGE)  # a later outage tells again


def test_one_unreachable_repository_is_told_even_while_another_works(work):
    cfg, _ = work
    execute(cfg, model=Model(), allow_paid=True)
    both(cfg)
    partly = Down({OTHER: IngestErrorCode.SERVER_ERROR})
    shown = toasts(cfg, *((partly, h) for h in (0, 12, 24)))
    assert shown[:2] == [[], []] and OTHER in shown[2][0] and REPO not in shown[2][0]


@pytest.mark.parametrize("code", LOUD)
def test_real_github_errors_still_tell_at_once(work, monkeypatch, code):
    cfg, path = work
    monkeypatch.setattr(cli, "HttpsTransport", lambda limits: down(code))
    assert cli.main(["run", "--config", str(path)]) == 2
    shown = (cfg.workspace_root / "notify.txt").read_text("utf-8").splitlines()
    assert shown == [f"Shipyap needs you|{REPO}: {code}"]
    assert history(cfg)[-1].endswith(f"exit=2 status=NEEDS_ATTENTION failures={code}")


def test_a_mixed_run_tells_the_real_error_not_the_temporary_one(work):
    cfg, _ = work
    both(cfg)
    mixed = Down({REPO: IngestErrorCode.NETWORK_ERROR, OTHER: IngestErrorCode.TLS_ERROR})
    result, shown = step(cfg, mixed)
    assert shown == [f"Shipyap needs you|{OTHER}: TLS_ERROR"]
    assert result.failures == [f"{OTHER}: TLS_ERROR"] and "NEEDS_ATTENTION" in result.statuses


def test_a_resumed_round_is_not_a_second_failed_run(work):
    cfg, _ = plan_config(work)
    both(cfg)
    partly = Down({OTHER: IngestErrorCode.NETWORK_ERROR})
    result, _ = step(cfg, partly)
    rounds = 1
    while "NEEDS_MODEL" in result.statuses:
        answer_all(cfg.workspace_root, Model(), NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
        result, _ = step(cfg, partly, resume=True)
        rounds += 1
    assert rounds >= 3
    record = json.loads((cfg.state / "github-outage.json").read_text("utf-8"))
    assert record["repositories"][OTHER]["runs"] == 1


@pytest.mark.parametrize("text", ["not json", "[]", '{"repositories": {"x": 1}}', "\xff"])
def test_an_unusable_outage_record_starts_over(work, text):
    cfg, _ = work
    cfg.state.mkdir(parents=True, exist_ok=True)
    (cfg.state / "github-outage.json").write_text(text, "latin-1")
    shown = toasts(cfg, (down(), 0), (down(), 12), (down(), 24))
    assert shown[:2] == [[], []] and shown[2][0].startswith(OUTAGE)


def test_an_outage_that_cannot_be_recorded_is_not_silent(work):
    cfg, _ = work
    (cfg.state / "github-outage.json").mkdir(parents=True)  # a directory: cannot be replaced
    result, shown = step(cfg, down())
    assert len(shown) == 1 and "OUTAGE_RECORD_UNWRITABLE" in shown[0]
    assert "NEEDS_ATTENTION" in result.statuses


def test_a_clock_set_back_cannot_tell_early(work):
    cfg, _ = work
    assert toasts(cfg, (down(), 100), (down(), 0), (down(), 3), (down(), 6)) == [[]] * 4
    assert toasts(cfg, (down(), 24))[0][0].startswith(OUTAGE)  # and does not stay quiet for ever


# --- still offline: no model call ---------------------------------------------------------------

OFFLINE = [IngestErrorCode.NETWORK_ERROR, IngestErrorCode.TIMEOUT]


def waiting_story(cfg):
    """One story found and recorded, none drafted yet."""
    found = engine.run(
        replace(cfg, max_new_drafts=0), Github(), model_factory=Model, now=NOW, allow_paid=True
    )
    assert found.new_candidates == 1 and not found.drafts_created


@pytest.mark.parametrize("code", OFFLINE)
def test_an_offline_run_makes_no_api_call_and_stays_quiet(work, code):
    cfg, _ = work
    waiting_story(cfg)
    model = Model()
    result = engine.run(cfg, down(code), model_factory=lambda: model, now=NOW, allow_paid=True)
    cli._tell(cfg, result, [])
    assert not model.generations and not model.counts
    assert result.statuses == ["GITHUB_RETRY_LATER"] and not result.failures
    assert "no model call" in " ".join(result.notes)
    assert (cfg.workspace_root / "notify.txt").read_text("utf-8") == ""
    # Online again: the waiting story is drafted as usual.
    assert execute(cfg, model=Model(), allow_paid=True).drafts_created == 1


@pytest.mark.parametrize("code", OFFLINE)
def test_an_offline_plan_run_asks_for_no_plan_call(work, code):
    cfg, _ = plan_config(work, author=False)
    waiting_story(replace(cfg, provider="anthropic-api"))
    result, shown = step(cfg, down(code))
    assert result.statuses == ["GITHUB_RETRY_LATER"] and shown == []
    assert not result.needs_model
    assert (
        json.loads((cfg.workspace_root / "model-outbox" / "needed.json").read_text("utf-8"))[
            "needed"
        ]
        == []
    )
    assert "NEEDS_MODEL" in step(cfg, Github())[0].statuses  # online again: asked as usual


def test_an_offline_run_leaves_an_unfinished_fact_check_for_the_next_run(work):
    cfg, _ = plan_config(work, author=False)
    result, _ = step(cfg, Github())
    while not result.follow_up_pending:
        answer_all(cfg.workspace_root, Model(), NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
        result, _ = step(cfg, Github(), resume=True)
    follow_up = cfg.state / "plan-follow-up.json"
    before = follow_up.read_bytes()
    result, shown = step(cfg, down())
    assert result.statuses == ["GITHUB_RETRY_LATER"] and shown == []
    assert not result.needs_model and follow_up.read_bytes() == before
    result, _ = step(cfg, Github())
    assert "NEEDS_MODEL" in result.statuses  # the same fact check is asked for again


@pytest.mark.parametrize("code", [IngestErrorCode.RATE_LIMITED, IngestErrorCode.SERVER_ERROR])
def test_a_github_side_problem_does_not_stop_a_waiting_story(work, code):
    cfg, _ = work
    waiting_story(cfg)
    assert not execute(cfg, down(), model=Model(), allow_paid=True).drafts_created  # offline
    result = execute(cfg, down(code), model=Model(), allow_paid=True)
    assert result.drafts_created == 1 and "GITHUB_RETRY_LATER" in result.statuses


def test_one_reachable_repository_means_the_run_is_online(work):
    cfg, _ = work
    waiting_story(cfg)
    assert not execute(cfg, down(), model=Model(), allow_paid=True).drafts_created  # offline
    both(cfg)
    partly = Down({OTHER: IngestErrorCode.NETWORK_ERROR})
    assert execute(cfg, partly, model=Model(), allow_paid=True).drafts_created == 1


# --- run-history.txt --------------------------------------------------------------------------


def test_each_run_adds_one_history_line_with_time_status_and_codes(work, monkeypatch):
    cfg, path = work
    execute(cfg, model=Model(), allow_paid=True)
    monkeypatch.setattr(cli, "HttpsTransport", lambda limits: down())
    assert cli.main(["run", "--config", str(path)]) == 0
    monkeypatch.setattr(cli, "HttpsTransport", lambda limits: Github())
    assert cli.main(["run", "--config", str(path)]) == 0
    first, second = history(cfg)
    stamp = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"
    assert re.fullmatch(
        rf"{stamp} exit=0 status=GITHUB_RETRY_LATER temporary={REPO}:NETWORK_ERROR", first
    )
    assert re.match(rf"{stamp} exit=0 status=", second) and "temporary" not in second


def test_a_run_that_stops_with_an_error_is_in_the_history_too(work, monkeypatch):
    cfg, path = work

    def crash(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk: secret path")

    monkeypatch.setattr(cli, "run", crash)
    assert cli.main(["run", "--config", str(path)]) == 2
    assert "exit=2 status=NEEDS_ATTENTION failures=LOCAL_IO_FAILED" in history(cfg)[-1]
    assert "secret" not in history(cfg)[-1]


def test_the_history_never_holds_free_text_keys_or_urls(work):
    cfg, _ = work
    result = engine.RunResult(
        statuses=["NEEDS_ATTENTION"],
        failures=[
            "fact check: S01 OUTDATED: sk-ant-secret https://example.org/?token=abc",
            f"{REPO}: PROVIDER_BAD_REQUEST: key sk-ant-secret",
            "anything else https://example.org SOME_TEXT",
        ],
    )
    cli._history(cfg, 2, result)
    line = history(cfg)[-1]
    assert line.endswith("failures=FACT_CHECK,PROVIDER_BAD_REQUEST,OTHER")
    assert not re.search(r"sk-ant|http|token|SOME_TEXT", line)


def test_the_history_is_capped_and_keeps_the_newest_lines(work):
    cfg, _ = work
    path = cfg.workspace_root / "run-history.txt"
    path.write_text("".join(f"old {n}\n" for n in range(5000)), "utf-8")
    cli._history(cfg, 0, engine.RunResult(statuses=["NO_CHANGES"]))
    lines = history(cfg)
    assert len(lines) == 500 and "NO_CHANGES" in lines[-1] and lines[-2] == "old 4999"
    noisy = engine.RunResult(statuses=["A" * 900], temporary=[f"{REPO}: X"] * 900)
    cli._history(cfg, 0, noisy)
    assert max(map(len, history(cfg))) <= 300


def test_an_unwritable_history_never_fails_the_run(work, monkeypatch, capsys):
    cfg, path = work
    execute(cfg, model=Model(), allow_paid=True)
    (cfg.workspace_root / "run-history.txt").mkdir()
    monkeypatch.setattr(cli, "HttpsTransport", lambda limits: Github())
    assert cli.main(["run", "--config", str(path)]) == 0
    assert "run-history.txt could not be written" in capsys.readouterr().out


def test_the_stop_file_leaves_no_history(work, monkeypatch):
    cfg, path = work
    execute(cfg, model=Model(), allow_paid=True)
    monkeypatch.setattr(cli, "HttpsTransport", lambda limits: Github())
    assert cli.main(["run", "--config", str(path)]) == 0
    assert len(history(cfg)) == 1
    (cfg.workspace_root / "STOP").write_text("", "utf-8")
    assert cli.main(["run", "--config", str(path)]) == 0
    assert len(history(cfg)) == 1
