"""The `pros` console entry point: `run`, `review`, `eval` and `repo`. Paid execution is an
explicit per-run flag; `eval` and `repo` are always offline."""

import argparse
import json
import re
import sqlite3
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import NoReturn

from shipyap.automation import repair
from shipyap.automation import review as review_page
from shipyap.automation.config import load_config
from shipyap.automation.engine import _ERRORS, RunResult, _code, run
from shipyap.automation.posted import check_posted
from shipyap.automation.review import REVIEW_LEDGER
from shipyap.drafting.errors import DraftingErrorCode
from shipyap.ingestion.github import DEFAULT_LIMITS
from shipyap.ingestion.transport import HttpsTransport
from shipyap.preferences.errors import PreferencesError
from shipyap.preferences.repositories import Mode, RepositoryPreferences


class RedactingArgumentParser(argparse.ArgumentParser):
    """argparse errors can echo raw argument values (e.g. a pasted token); never print them."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: invalid or missing arguments (values not shown)\n")


def _port(value: str) -> int:
    """A TCP port; 0 lets the system pick a free one."""
    port = int(value)
    if not 0 <= port <= 65535:
        raise ValueError
    return port


REVIEW_LINK = "shipyap://review/"  # + a 64-hex story id; scripts\open-review.ps1 opens it


def _tell(config, result, posted: list[str]) -> None:
    """Toasts for what the owner must act on, plus last-run.txt (always written). Shelved drafts
    are listed in both: the review page hides them, so this is where the owner learns of them."""
    try:
        waiting = repair.shelved(config.drafts)
    except OSError:
        waiting = []
    run = result.summary
    if run is None:
        lines = [
            f"{datetime.now(UTC):%Y-%m-%d %H:%M} UTC: {' / '.join(dict.fromkeys(result.statuses))}",
            f"drafts created {result.drafts_created}, estimated spend ${result.estimated_usd:.4f} "
            f"reserved (a ceiling), ${result.charged_usd:.4f} at list price for the usage reported",
        ]
        failures, refusals, shelved = result.failures, result.refusals, result.shelved
        repairs, notes = result.repairs, result.notes
    else:
        # The plan route (C3): the whole run, from its first round to this one.
        started = run["started_at"].replace("T", " ")[:16]
        lines = [
            f"{datetime.now(UTC):%Y-%m-%d %H:%M} UTC: {' / '.join(dict.fromkeys(run['statuses']))}"
            f" (claude-plan run of {run['rounds']} round(s) since {started} UTC)",
            f"drafts created {run['drafts_created']}, plan calls used {run['calls']} (your Claude "
            f"plan, no API credits), ${Decimal(run['charged_usd']):.4f} API list-price "
            "equivalent (not charged)",
        ]
        failures, refusals, shelved = run["failures"], run["refusals"], run["shelved"]
        repairs, notes = run["repairs"], run["notes"]
    lines += [
        *(f"needs you: {failure}" for failure in failures),
        *(f"refused: {line}" for line in refusals),
        *(f"needs you: draft shelved {line}" for line in shelved),
        *(f"repair: {line}" for line in repairs),
        *(f"shelved (hidden from review): {sid[:12]}: {'; '.join(why)}" for sid, why in waiting),
        *(f"note: {note}" for note in notes),
        *(f"post: {message}" for message in posted),
    ]
    try:
        (config.workspace_root / "last-run.txt").write_text("\n".join(lines) + "\n", "utf-8")
    except OSError:
        pass
    # For the timer's PowerShell wrapper (scripts\\run-and-notify.ps1), which shows them as
    # Windows notifications: "Title|Text", or "Title|Text|shipyap://review/<story id>" for a
    # toast whose Review button opens that draft. Python itself never starts a process.
    toasts = []
    # The plan route (C3) tells of a draft once its fact check and repair have finished
    # (`checked_story`), not in a round that still waits for them.
    ready = result.draft_story if result.drafts_created else result.checked_story
    if ready and not result.shelved and not result.follow_up_pending:
        count = len({*review_page.waiting(config), ready})
        toasts.append(
            f"Shipyap: {count} draft{'' if count == 1 else 's'} ready to review"
            "|Click Review to open it, then approve or reject."
            f"|{REVIEW_LINK}{ready}"
        )
    toasts += [f"Draft shelved (not shown for review)|{line[:200]}" for line in result.shelved]
    toasts += [f"Shipyap|{message}" for message in posted]
    if result.usage_limit is not None:
        # Its own toast, in full: the generic one below is cut at 200 characters.
        drafted = bool(result.drafts_created)
        toasts.append(
            "Shipyap: Anthropic usage limit reached"
            f"|{result.usage_limit.owner_message(drafted=drafted)}"
        )
    if result.outage:
        toasts.append(f"Shipyap needs you|{result.outage}")
    others = [f for f in result.failures if DraftingErrorCode.PROVIDER_USAGE_LIMIT not in f]
    if others:
        toasts.append(f"Shipyap needs you|{others[0][:200]}")
    try:
        (config.workspace_root / "notify.txt").write_text(
            "".join(line.replace("\n", " ") + "\n" for line in toasts), "utf-8"
        )
    except OSError:
        pass


HISTORY = "run-history.txt"
HISTORY_LINES = 500
HISTORY_WIDTH = 300
_CODE = re.compile(
    r"(?:(?:[\w.-]+/[\w.-]+|[a-z]+|snapshot [\w.-]+): )?([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)\b"
)


def _failure_code(failure: str) -> str:
    """The fixed code a failure line starts with. Its text (which can quote a draft, a model
    reply or a path) never reaches the history."""
    if failure.startswith("fact check"):
        return "FACT_CHECK"
    match = _CODE.match(failure)
    return match[1] if match else "OTHER"


def _history(config, exit_code: int, result) -> None:
    """One line per `pros run` (a plan run has one per round) in run-history.txt: UTC time, exit
    code, statuses and fixed failure codes. The newest HISTORY_LINES are kept. Best effort: the
    history never changes a run's outcome."""
    parts = [
        f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}",
        f"exit={exit_code}",
        f"status={','.join(dict.fromkeys(result.statuses))}",
    ]
    if result.temporary:
        parts.append(f"temporary={','.join(t.replace(': ', ':') for t in result.temporary)}")
    if result.failures:
        codes = dict.fromkeys(_failure_code(f) for f in result.failures)
        parts.append(f"failures={','.join(codes)}")
    line = " ".join(parts)[:HISTORY_WIDTH]
    path = config.workspace_root / HISTORY
    try:
        kept = path.read_text("utf-8", errors="replace").splitlines() if path.exists() else []
        temporary = path.with_name(f"{HISTORY}.tmp")
        temporary.write_text("\n".join([*kept, line][-HISTORY_LINES:]) + "\n", "utf-8")
        temporary.replace(path)
    except OSError:
        print(f"{HISTORY} could not be written; the run itself is not affected.")


def _stopped(config, code: str) -> int:
    """A run that ended in an error: exit 2, and in the history when the config was readable."""
    if config is not None:
        _history(config, 2, RunResult(statuses=["NEEDS_ATTENTION"], failures=[code]))
    return 2


def _factcheck(args, model_factory=None) -> int:
    """`pros factcheck`: preview (free) or, with --allow-paid, re-run only the fact check of
    one existing draft. Exit 0 on success; 2 when it could not run."""
    from shipyap.automation import recheck
    from shipyap.automation.engine import _ERRORS, _code, _production_model

    try:
        config = load_config(args.config)
        prepared = recheck.prepare(config, args.draft)
        for line in recheck.preview_lines(prepared):
            print(line)
        if not args.allow_paid:
            print("Preview only: nothing was sent. Add --allow-paid to run this one fact check.")
            return 0
        done = recheck.run(config, args.draft, model_factory or _production_model)
    except _ERRORS as exc:
        print(f"NEEDS_ATTENTION: {_code(exc)}")
        return 2
    for line in recheck.result_lines(done):
        print(line)
    return 2 if done.error else 0


def _eval(parser, args) -> int:
    from shipyap.automation import evaluation, publication_replay

    if args.cases is None and args.workspace is None:
        parser.error("eval needs --cases, --workspace or both")
    if args.check and args.cases is None:
        parser.error("--check needs --cases (its expected.json)")
    if args.profile == "public":
        if args.cases is None or args.workspace is not None:
            parser.error("public eval needs --cases and refuses --workspace")
        from shipyap.automation.eval_profiles import public_cases

        try:
            args.cases = public_cases(args.cases)
        except ValueError:
            print("EVAL_CASES_INVALID: PUBLIC_CASES_INVALID")
            return 2
    try:
        stories, drafts = evaluation.load_cases(args.cases) if args.cases else ([], [])
        if args.workspace is not None:
            stories += evaluation.load_workspace(args.workspace)
        decisions = evaluation.load_decisions(args.workspace) if args.workspace else []
        report = evaluation.evaluate(stories, drafts, decisions)
        publications = publication_replay.load_replays(args.cases) if args.cases else []
        expected = (
            json.loads((args.cases / "expected.json").read_text(encoding="utf-8"))
            if args.check
            else {}
        )
    except (evaluation.CaseError, sqlite3.Error, OSError, ValueError, KeyError) as exc:
        detail = str(exc) if isinstance(exc, evaluation.CaseError) else type(exc).__name__
        print(f"EVAL_CASES_INVALID: {detail}")
        return 2
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")  # model text on a legacy console
    for line in evaluation.render(report):
        print(line)
    for result in publications:
        print(
            f"PUBLICATION {result.name}: recorded sends={result.recorded_sends}; replay creates={result.create_calls}; outcomes={', '.join(result.outcomes)}"
        )
    live = None
    if args.workspace is not None:
        from shipyap.automation import live_drafts
        from shipyap.automation.config import AutomationError
        from shipyap.publication.errors import PublicationError
        from shipyap.review.service import ReviewError
        from shipyap.stories.errors import StoryError

        if (args.workspace / live_drafts.CONFIG_FILE).is_file():
            try:
                live = live_drafts.replay_live(args.workspace)
            except (AutomationError, ReviewError, StoryError, PublicationError, sqlite3.Error):
                print("EVAL_CASES_INVALID: the workspace's drafts could not be read")
                return 2
            for line in live_drafts.render(live):
                print(line)
        else:
            print(f"LIVE skipped: no {live_drafts.CONFIG_FILE} in the workspace")
    if not args.check:
        return 0
    for line in evaluation.known_gaps(report, expected):
        print(line)
    failures = evaluation.gate_failures(report, expected)
    failures += publication_replay.failures(publications, expected.get("publications", {}))
    if args.workspace is not None:
        pins = expected.get("workspace_drafts") or {}
        if live is not None or pins:
            failures += live_drafts.pin_failures(live or [], pins)
    for failure in failures:
        print(f"GATE FAIL {failure}")
    print("GATE PASS" if not failures else f"GATE FAIL ({len(failures)})")
    return 1 if failures else 0


def _settings(args) -> int:
    """`pros settings`: the config as pros itself reads it (TOML quoting, escapes and relative
    paths resolved), for scripts\\run-and-notify.ps1 and scripts\\model-plan.ps1, which must
    not parse TOML themselves. Offline; nothing secret is in the config. Exit 2 when invalid."""
    try:
        config = load_config(args.config)
    except _ERRORS as exc:
        print(f"NEEDS_ATTENTION: {_code(exc)}")
        return 2
    values = {
        "settings_version": "1",
        "workspace_root": str(config.workspace_root),
        "provider": config.provider,
        "model": config.model,
        "plan_calls_per_day": config.plan_calls_per_day,
        "plan_timeout_seconds": config.plan_timeout_seconds,
        "plan_window": config.plan_window,
    }
    # ASCII only, so any console code page passes a non-ASCII path through intact.
    return 0 if _write_stdout("settings", json.dumps(values) + "\n") else 2


def _write_stdout(prog: str, text: str) -> bool:
    stdout = sys.stdout
    try:
        if stdout is None:  # started with the standard output descriptor closed
            raise OSError
        stdout.write(text)
        stdout.flush()
    except (OSError, ValueError) as exc:
        if isinstance(exc, ValueError) and not getattr(stdout, "closed", False):
            raise
        print(
            f"{prog}: error: STDOUT_WRITE_FAILED: report could not be written to standard output",
            file=sys.stderr,
        )
        return False
    return True


def _repo(args) -> int:
    """`pros repo set` creates or updates one repository's mode; `pros repo list` lists every
    saved repository. Offline: no GitHub request, no credential, no publisher state touched.
    Exit 0 on success; 2 for every refusal, as a fixed code on stderr."""
    prog = f"repo-{args.action}"
    try:
        if args.action == "set":
            with RepositoryPreferences.open(args.db, create=True) as store:
                saved = store.set_mode(args.repo, args.mode, datetime.now(UTC))
            text = f"{prog}: {saved.repo_id} {saved.mode.value}\n"
        else:
            with RepositoryPreferences.open(args.db, create=False) as store:
                listed = store.list()
            text = f"{prog}: {len(listed)} repositor{'y' if len(listed) == 1 else 'ies'}\n"
            text += "".join(f"  {item.repo_id} {item.mode.value}\n" for item in listed)
    except PreferencesError as exc:
        line = f"{prog}: error: {exc.code.value}: {exc}\n"
        print(line.encode("ascii", "backslashreplace").decode("ascii"), end="", file=sys.stderr)
        return 2
    return 0 if _write_stdout(prog, text) else 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = RedactingArgumentParser(prog="shipyap")
    subcommands = parser.add_subparsers(dest="command", required=True)
    init = subcommands.add_parser(
        "init", help="create a workspace without overwriting existing data"
    )
    init.add_argument("--workspace", type=Path, required=True)
    init.add_argument("--repo", required=True, metavar="OWNER/REPO")
    init.add_argument(
        "--utc-offset",
        help="fixed posting offset, e.g. +05:30 or --utc-offset=-04:00; defaults to this machine's current offset",
    )
    subcommands.add_parser(
        "demo", help="start a fresh synthetic offline demo; scheduling is impossible"
    )
    command = subcommands.add_parser(
        "run", help="inspect public evidence and prepare a review draft"
    )
    command.add_argument("--config", type=Path, required=True)
    command.add_argument(
        "--allow-paid",
        action="store_true",
        help="authorize this manual run's bounded model requests",
    )
    command.add_argument(
        "--reexamine",
        action="append",
        default=[],
        metavar="OWNER/REPO",
        help="read this repository again with the current evidence selection (needs --allow-paid)",
    )
    command.add_argument(
        "--retry-now",
        action="store_true",
        help="after raising the Anthropic usage limit, run now instead of waiting for its reset",
    )
    command.add_argument(
        "--resume",
        action="store_true",
        help="provider claude-plan: continue after scripts\\model-plan.ps1 answered the requests",
    )
    settings = subcommands.add_parser(
        "settings",
        help="print the resolved settings the PowerShell wrappers need, as JSON (offline)",
    )
    settings.add_argument("--config", type=Path, required=True)
    review = subcommands.add_parser(
        "review", help="open the review page with your saved channel and the next free slot"
    )
    review.add_argument("--config", type=Path, required=True)
    review.add_argument("--port", type=_port, default=8765, metavar="0-65535")
    recheck = subcommands.add_parser(
        "factcheck",
        help="re-run only the fact check on an existing draft (paid only with --allow-paid)",
    )
    recheck.add_argument("--config", type=Path, required=True)
    recheck.add_argument("--draft", required=True, metavar="STORY_ID", help="8 to 64 hex")
    recheck.add_argument(
        "--allow-paid",
        action="store_true",
        help="send the one fact-check request; without it, only preview it (free)",
    )
    evaluate = subcommands.add_parser(
        "eval", help="replay every stored model reply through the current checks (offline)"
    )
    evaluate.add_argument("--cases", type=Path, help="a committed case directory, e.g. evals")
    evaluate.add_argument(
        "--profile",
        choices=("private", "public"),
        default="private",
        help="private: existing real cases; public: only CASES/public synthetic cases",
    )
    evaluate.add_argument(
        "--workspace", type=Path, help="also replay automation.sqlite here (opened read-only)"
    )
    evaluate.add_argument(
        "--check", action="store_true", help="exit 1 unless --cases/expected.json holds"
    )
    repo = subcommands.add_parser(
        "repo", help="set or list which repositories get posts (focus, occasional or off)"
    )
    actions = repo.add_subparsers(dest="action", required=True)
    repo_set = actions.add_parser(
        "set",
        help="set one repository's mode",
        description=(
            "Offline: set one repository's publishing mode. focus is preferred, occasional is "
            "eligible with lower priority, off excludes it from automatic story selection (the "
            "record is kept). A mode is not a promise of a post and does not check that the "
            "repository exists."
        ),
    )
    repo_set.add_argument("--repo", required=True, help="explicit GitHub OWNER/REPOSITORY")
    repo_set.add_argument("--mode", required=True, choices=tuple(Mode), help="publishing mode")
    repo_set.add_argument("--db", type=Path, required=True, help="local SQLite preferences file")
    repo_list = actions.add_parser(
        "list",
        help="list saved repositories and modes",
        description="Offline: list saved repositories and modes, including those set to off.",
    )
    repo_list.add_argument("--db", type=Path, required=True, help="local SQLite preferences file")
    publication = subcommands.add_parser(
        "publication", help="preview or explicitly apply offline publication-history migration"
    )
    publication.add_argument("action", choices=("migrate",))
    target = publication.add_mutually_exclusive_group(required=True)
    target.add_argument("--config", type=Path, help="the workspace's pros.toml")
    target.add_argument("--ledger", type=Path)
    publication.add_argument("--drafts", type=Path)
    publication.add_argument(
        "--apply",
        action="store_true",
        help="back up, then change this ledger; omit for a disposable-copy preview",
    )
    args = parser.parse_args(argv)
    if args.command == "publication":
        from shipyap.publication.errors import PublicationError
        from shipyap.publication.migration import apply_with_backup, preview

        if args.config is not None:
            from shipyap.automation.config import AutomationError

            try:
                config = load_config(args.config)
            except AutomationError as exc:
                print(f"NEEDS_ATTENTION: {exc}")
                return 2
            args.ledger = config.state / REVIEW_LEDGER
            args.drafts = args.drafts or config.drafts
        try:
            result = (
                apply_with_backup(args.ledger, args.drafts)
                if args.apply
                else preview(args.ledger, args.drafts)
            )
        except (PublicationError, sqlite3.Error, OSError, ValueError, KeyError):
            print(
                "PUBLICATION_MIGRATION_FAILED: the selected ledger or identity evidence is unusable"
            )
            return 2
        print(json.dumps(result, indent=2))
        return 1 if result["unresolved_approvals"] else 0
    if args.command == "init":
        from shipyap.automation.initialise import InitError, initialise

        try:
            config = initialise(args.workspace, args.repo, args.utc_offset)
        except InitError as exc:
            print(f"INIT_FAILED: {exc}")
            return 2
        print(f"Workspace ready. Config: {config.workspace_root / 'pros.toml'}")
        print(f'Review: shipyap review --config "{config.workspace_root / "pros.toml"}"')
        print(
            "No credentials, network calls or approvals were used. Existing files were preserved."
        )
        return 0
    if args.command == "demo":
        from shipyap.automation.demo import serve

        return serve()
    if args.command == "repo":
        return _repo(args)
    if args.command == "eval":
        return _eval(parser, args)
    if args.command == "factcheck":
        return _factcheck(args)
    if args.command == "settings":
        return _settings(args)
    if args.command == "review":
        from shipyap.automation.review import serve

        return serve(args.config, args.port)
    config = None
    try:
        config = load_config(args.config)
        result = run(
            config,
            HttpsTransport(DEFAULT_LIMITS),
            allow_paid=args.allow_paid,
            reexamine=tuple(args.reexamine),
            retry_now=args.retry_now,
            resume=args.resume,
        )
        if result.statuses == ["STOPPED"]:
            print("STOPPED: remove the STOP file in your workspace to run again. Nothing was done.")
            return 0
        if result.statuses == ["NO_REPOSITORIES"]:
            _tell(config, result, [])
            _history(config, 2, result)
            print(result.failures[0])
            return 2
        posted = check_posted(
            config.state / REVIEW_LEDGER,
            channels=(config.buffer_channel_id, config.x_channel_id),
        )
        _tell(config, result, posted)
        code = 3 if result.needs_model else 2 if result.failures else 0
        _history(config, code, result)
        print(" / ".join(dict.fromkeys(result.statuses)))
        print(f"Repositories inspected: {result.repositories_inspected}")
        print(f"New evidence examined: {result.evidence_examined}")
        print(f"New story candidates: {result.new_candidates}")
        print(f"Existing available candidates: {result.existing_available}")
        print(f"Drafts created: {result.drafts_created}")
        print(f"Estimated model spending (reserved maximum): ${result.estimated_usd:.4f}")
        print(f"List price of the usage reported: ${result.charged_usd:.4f}")
        for line in result.repairs:
            print(f"  REPAIR {line}")
        for line in result.shelved:
            print(f"  SHELVED {line}")
        print(f"Failures requiring intervention: {len(result.failures)}")
        for failure in result.failures:
            print(f"  {failure}")
        for line in result.refusals:
            print(f"  REFUSED {line}")
        for note in result.notes:
            print(f"  NOTE {note}")
        for message in posted:
            print(f"  POST {message}")
        for draft in result.draft_paths:
            print(f"Review bundle: {draft}")
        print("Drafts are UNAPPROVED; semantic support remains UNKNOWN.")
        print(f'Review: shipyap review --config "{args.config}"')
        if config.plan_route:
            print(
                "Route: claude-plan (your Claude subscription, no API credits; the dollar "
                "figures above are API list-price equivalents, not charges)"
            )
        if result.summary is not None:
            run_so_far = result.summary
            print(
                f"Whole run so far ({run_so_far['rounds']} round(s)): drafts created "
                f"{run_so_far['drafts_created']}, plan calls used {run_so_far['calls']}, "
                f"${Decimal(run_so_far['charged_usd']):.4f} API list-price equivalent"
            )
        if result.needs_model:
            print(
                f"NEEDS_MODEL: {len(result.needs_model)} request(s) wait in model-outbox; "
                "scripts\\model-plan.ps1 answers them, then run pros run --resume"
            )
        return code
    except _ERRORS as exc:
        print(f"NEEDS_ATTENTION: {_code(exc)}")
        return _stopped(config, _code(exc))
    except (ValueError, KeyError, TypeError):
        # Unusable local state must not echo persisted model/source content.
        print("NEEDS_ATTENTION: STATE_INVALID")
        return _stopped(config, "STATE_INVALID")


if __name__ == "__main__":
    raise SystemExit(main())
