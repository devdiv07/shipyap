"""One manual discovery-to-review run, using the existing application services.

Repository evidence progress never gates drafting of AVAILABLE backlog candidates. A recorded
generation response is recovered through story-generate's parser and discovery registration;
neither a malformed response nor an uncertain paid call is treated as successful evidence.
"""

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

from shipyap.automation import factcheck, outage, plan_route, repair, rotation
from shipyap.automation.config import AutomationError, Config
from shipyap.automation.selection import select_sources
from shipyap.automation.state import State, run_lock
from shipyap.drafting.errors import (
    DraftingError,
    DraftingErrorCode,
    GenerationRejected,
    Phase,
)
from shipyap.drafting.models import Drafter, ModelReply, ModelRequest, Usage
from shipyap.drafting.policy import charge_estimate, counted_estimate
from shipyap.drafting.prompt import LENGTH_P5, absolute_phrases, ai_phrases
from shipyap.drafting.service import checked_input
from shipyap.drafting.story_draft import (
    OutputState,
    StoryDraftError,
    StoryDraftFailed,
    drafted_format,
    plan_story_draft,
    recover_story_draft,
    run_story_draft,
    story_paths,
)
from shipyap.drafting.story_service import (
    StoryGenerationError,
    StoryGenerationFailed,
    discovery_refusals,
    plan_story_generation,
    run_story_generation,
)
from shipyap.editorial.errors import EditorialError
from shipyap.editorial.inputs import parse_response
from shipyap.editorial.models import MAX_POST_CHARS, MAX_SEGMENTS, DraftStatus
from shipyap.editorial.service import build_from_response, prepare_build
from shipyap.editorial.sources import load_verified_snapshot
from shipyap.editorial.supersession import Record
from shipyap.evidence.report import canonical_json
from shipyap.ingestion.errors import IngestErrorCode, IngestionError
from shipyap.ingestion.github import Transport
from shipyap.ingestion.request import IngestionRequest, parse_allow_repo
from shipyap.ingestion.service import run_ingestion
from shipyap.preferences.errors import PreferencesError
from shipyap.preferences.repositories import Mode, RepositoryPreferences
from shipyap.stories.backlog import RecordOutcome, StoryBacklog, StoryState
from shipyap.stories.discovery import list_backlog, run_discovery
from shipyap.stories.errors import StoryError

_ERRORS = (
    AutomationError,
    DraftingError,
    EditorialError,
    IngestionError,
    PreferencesError,
    StoryError,
    StoryDraftError,
    StoryDraftFailed,
    StoryGenerationError,
    StoryGenerationFailed,
    GenerationRejected,
    sqlite3.Error,
    OSError,
)


def _code(error: Exception, *, drafted: bool = False) -> str:
    if isinstance(error, AutomationError):
        return str(error)
    if hasattr(error, "cause"):
        return _code(error.cause, drafted=drafted)
    if isinstance(error, DraftingError):
        if error.code == DraftingErrorCode.PROVIDER_USAGE_LIMIT:
            return f"{error.code}: {error.owner_message(drafted=drafted)}{error.detail()}"
        if error.code == DraftingErrorCode.BUDGET_EXCEEDED:
            return f"{error.code}{error.detail()}: {_RAISE_CAP}"
        return f"{error.code}{error.detail()}"
    return str(error.code) if hasattr(error, "code") else "LOCAL_IO_FAILED"


_RAISE_CAP = "this run's model calls would go over max_cost_usd; raise max_cost_usd in pros.toml"

# The fact check's draft segments are the post, which the checker caps at MAX_POST_CHARS. A
# JSON-escaped code point takes at most six bytes; reserve one token per byte, plus framing for
# every allowed segment's identifier. A longer draft is blocked anyway, and the provider's real
# count is checked against this hold before the fact-check request is sent.
FACT_CHECK_SEGMENT_TOKENS = MAX_POST_CHARS * 6 + MAX_SEGMENTS * 64


def budget_refusal(required: Decimal, spent: Decimal, cap: Decimal) -> str:
    """The plain-words refusal: what was needed, what was left, and the pros.toml key to raise."""
    suggested = ((spent + required) * 20).to_integral_value(ROUND_CEILING) / 20
    return (
        f"DRAFT_AND_FACT_CHECK_BUDGET_EXCEEDED: need ${required:.4f}, remaining "
        f"${cap - spent:.4f} of max_cost_usd ${cap} for this run; no draft call made. "
        f"Raise max_cost_usd in pros.toml to at least '{suggested:.2f}' to allow it"
    )


def request_hash(request: ModelRequest) -> str:
    return hashlib.sha256(canonical_json(asdict(request)).encode()).hexdigest()


@dataclass
class RunResult:
    repositories_inspected: int = 0
    evidence_examined: int = 0
    new_candidates: int = 0
    existing_available: int = 0
    drafts_created: int = 0
    draft_story: str = ""  # story id of the draft created this run, if any
    estimated_usd: Decimal = Decimal(0)  # reserved ceilings, summed
    charged_usd: Decimal = Decimal(0)  # list price of the usage the provider reported
    statuses: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)  # "repo: story key: reason code", one each
    draft_paths: list[Path] = field(default_factory=list)
    snapshots: list[Path] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # style flags for the owner; never failures
    repairs: list[str] = field(default_factory=list)  # one line per repaired draft, with its cost
    shelved: list[str] = field(default_factory=list)  # drafts shelved this run, with reasons
    temporary: list[str] = field(default_factory=list)  # "repo: code", retried next run
    outage: str = ""  # GitHub out of reach for long enough to tell the owner, once
    usage_limit: DraftingError | None = None  # the provider's usage-limit refusal, if any
    # The plan route (C3) only; always empty on the anthropic-api route.
    needs_model: list[str] = field(default_factory=list)  # request hashes waiting in the outbox
    plan_blocked: DraftingError | None = None  # a reply that generated nothing (sign-in, limit)
    plan_cap: bool = False  # plan_calls_per_day stopped a request this run
    follow_up_pending: bool = False  # a new draft's fact check or repair waits for a reply
    checked_story: str = ""  # a draft whose fact check and repair finished this run
    summary: dict | None = None  # the whole plan run so far, every round (for last-run.txt)


USAGE_LIMIT_HOLD = timedelta(hours=24)  # when the provider gives no reset time


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")  # sorts as text


STOP_FILE = "STOP"  # create this file in the workspace root to stop every run
STYLE_MAX_CHARS = 1300  # p2 asks for 800 to 1,200; the checker's hard limit stays 3,000


def _paid_drafts_this_week(state, now: datetime) -> int:
    """Paid draft requests recorded since Monday 00:00 UTC of the current ISO week."""
    monday = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    rows = state.db.execute("SELECT attempted_at FROM spending WHERE kind = 'draft'").fetchall()
    return sum(1 for (at,) in rows if datetime.fromisoformat(at) >= monday)


def _style_notes(plan, config) -> list[str]:
    """What the owner should look at in review. Nothing here edits or blocks the draft."""
    notes = []
    if plan.story.repo_id not in config.authors:
        notes.append(
            f"draft: no [author] entry for {plan.story.repo_id}, so it is written in the third "
            "person; add one to pros.toml for drafts in your voice"
        )
    text = (plan.paths.draft / "draft.txt").read_text(encoding="utf-8").removesuffix("\n")
    if plan.post_format is None:
        if len(text) > STYLE_MAX_CHARS:
            notes.append(
                f"draft: {len(text)} characters, over the 1,300 target; shorten it or reject it "
                "in review"
            )
    elif not LENGTH_P5[0] <= len(text) <= LENGTH_P5[1]:
        notes.append(
            f"draft: {len(text)} characters, outside the {LENGTH_P5[0]}-{LENGTH_P5[1]} target "
            "for voice dry-nerdy; shorten it or reject it in review"
        )
    absolute = absolute_phrases(text)
    if absolute:
        notes.append(
            f"draft: absolute claim(s): {', '.join(absolute)}; keep only if the cited lines say "
            "exactly that"
        )
    phrases = ai_phrases(text)
    if phrases:
        notes.append(f"draft: machine-sounding phrase(s): {', '.join(phrases)}; edit in review")
    return notes


def _rotation_arguments(config: Config) -> dict:
    """What plan_story_draft needs for the voice: nothing new for "plain" (p4, unchanged); for
    "dry-nerdy" the style file and the last post's repository and format."""
    if config.voice != "dry-nerdy":
        return {}
    last = rotation.load(config.state).last
    return {
        "voice": config.voice,
        "style": config.author_style,
        "last_repo": last.repo if last else None,
        "last_format": last.format if last else None,
    }


def _closing_arguments(config: Config) -> dict:
    """The closing line settings (C2c); nothing when the link is off (voice plain by default)."""
    if not config.links_repo:
        return {}
    return {"link_repo": True, "built_by_me_line": config.built_by_me_line}


def _record_rotation(config: Config, plan, result) -> None:
    """Remember a new dry-nerdy draft's repository and actual format, so the next draft avoids
    both. A repeat that could not be avoided (one repository with stories, no code line for a
    punchline) is recorded with a note; the rotation never stops a draft. A story already
    recorded (a recovered run) is not recorded twice."""
    if plan.post_format is None:
        return
    memory = rotation.load(config.state)
    if any(e.story_id == plan.story.story_id for e in memory.entries):
        return
    response = parse_response((plan.paths.draft / "response.json").read_bytes())
    entry = rotation.Entry(
        plan.story.story_id, plan.story.repo_id, drafted_format(response.segments), config.voice
    )
    if entry.format != plan.post_format:
        result.notes.append(
            f"draft: asked for format {plan.post_format}, the draft is {entry.format}"
        )
    reason = memory.refusal(entry)
    if reason in ("FORMAT_REPEATED", "REPO_REPEATED"):
        result.notes.append(f"draft: rotation {reason}: no other choice was available this run")
    rotation.record(config.state, entry, allow_repeat=True)


def _fact_check(config, budget, result, plan) -> None:
    """The second-model check of a new draft against every file of its snapshot. Its failure
    never hides the draft: the owner is told the check did not run."""
    budget.kind = "fact_check"
    try:
        verdicts = factcheck.run_fact_check(budget, config.model, plan.snapshot, plan.paths.draft)
    except factcheck.FactCheckError as exc:
        result.failures.append(f"fact check: {exc.code}; read the draft against the repo yourself")
        return
    except _ERRORS as exc:
        result.failures.append(
            f"fact check: {_code(exc, drafted=True)}; read the draft against the repo yourself"
        )
        return
    factcheck.save(config.state, plan.story.story_id, plan.paths.draft, verdicts)
    _report_fact_check(result, verdicts)


def _report_fact_check(result, verdicts) -> None:
    flagged = [v for v in verdicts if v.verdict in factcheck.FLAGGED]
    unsure = [v for v in verdicts if v.verdict == "UNVERIFIABLE"]
    for v in flagged:
        result.failures.append(f"fact check: {v.segment_id} {v.verdict}: {v.reason}")
    if unsure:
        result.notes.append(
            "fact check: not verifiable from the files: "
            + ", ".join(v.segment_id for v in unsure)
            + " (confirm these yourself)"
        )
    if not flagged:
        result.notes.append(
            "fact check: no sentence flagged as outdated, contradicted or overstated"
        )


class _Budget:
    """Cumulative counted maximum reservation, including failed/uncertain generation calls."""

    def __init__(self, config: Config, state: State, factory: Callable[[], Drafter], result):
        self.cap = Decimal(config.max_cost_usd)
        self.state, self.factory, self.result = state, factory, result
        self.model: Drafter | None = None
        self.fact_check_hold = Decimal(0)
        self.draft_snapshot = None

    def adapter(self):
        if self.model is None:
            self.model = self.factory()  # the production key is read lazily, only for new work
        return self.model

    def _call(self, method: str, request):
        """One provider call. After a usage-limit refusal, no further request is sent this run."""
        if self.result.usage_limit is not None:
            raise self.result.usage_limit
        try:
            return getattr(self.adapter(), method)(request)
        except DraftingError as exc:
            if exc.code == DraftingErrorCode.PROVIDER_USAGE_LIMIT:
                self.result.usage_limit = exc
            raise

    def counted(self, request, tokens):
        estimate = counted_estimate(request.model, tokens, request.max_tokens)
        held = self.fact_check_hold if self.kind != "fact_check" else Decimal(0)
        if self.result.estimated_usd + held + estimate.max_cost_usd > self.cap:
            raise DraftingError(
                DraftingErrorCode.BUDGET_EXCEEDED, phase=Phase.COUNT, estimate=estimate
            )
        return estimate

    def count_input_tokens(self, request):
        tokens = self._call("count_input_tokens", request)
        if self.kind == "draft" and self.draft_snapshot is not None:
            check = factcheck.build_request(request.model, self.draft_snapshot, [])
            base_tokens = self._call("count_input_tokens", check)
            self.fact_check_hold = counted_estimate(
                request.model, base_tokens + FACT_CHECK_SEGMENT_TOKENS, check.max_tokens
            ).max_cost_usd
            draft_cost = counted_estimate(request.model, tokens, request.max_tokens).max_cost_usd
            if self.result.estimated_usd + draft_cost + self.fact_check_hold > self.cap:
                required = draft_cost + self.fact_check_hold
                self.fact_check_hold = Decimal(0)
                raise AutomationError(budget_refusal(required, self.result.estimated_usd, self.cap))
        if self.kind == "fact_check" and self.fact_check_hold:
            actual = counted_estimate(request.model, tokens, request.max_tokens).max_cost_usd
            if actual > self.fact_check_hold:
                raise AutomationError("FACT_CHECK_RESERVATION_EXCEEDED")
        self.counted(request, tokens)  # before story-draft writes its attempt marker
        self.count = (request_hash(request), tokens)
        return tokens

    def generate(self, request):
        digest, tokens = self.count
        if digest != request_hash(request):
            raise AutomationError("COUNT_REQUEST_MISMATCH")
        estimate = self.counted(request, tokens).max_cost_usd
        with self.state.db:
            row = self.state.db.execute(
                "INSERT INTO spending(kind, request_hash, estimated_usd, "
                "attempted_at) VALUES (?, ?, ?, ?)",
                (self.kind, digest, str(estimate), datetime.now(UTC).isoformat()),
            ).lastrowid
        self.result.estimated_usd += estimate  # reserve even if the call raises
        try:
            reply = self._call("generate", request)
        except DraftingError as exc:
            if exc.code == DraftingErrorCode.PROVIDER_USAGE_LIMIT:
                # Refused before processing, so not billed: release the reservation, and the
                # request does not use a weekly draft slot.
                with self.state.db:
                    self.state.db.execute("DELETE FROM spending WHERE id = ?", (row,))
                self.result.estimated_usd -= estimate
            raise
        self.result.charged_usd += charge_estimate(request.model, reply.usage)
        return reply


class _PlanBudget(_Budget):
    """The plan route (C3). A plan call costs no API credits, so nothing is reserved against
    max_cost_usd; every call is still recorded in `spending` (estimated 0), so the weekly draft
    cap counts plan drafts too. `charged_usd` stays the API list price of the reported usage,
    for comparison only. After a reply that generated nothing, no call is made this run."""

    def _call(self, method: str, request):
        if self.result.plan_blocked is not None:
            raise plan_route.PlanBlocked(self.result.plan_blocked)
        model = self.adapter()
        model.kind = self.kind
        return getattr(model, method)(request)

    def count_input_tokens(self, request):
        tokens = self._call("count_input_tokens", request)
        self.count = (request_hash(request), tokens)
        return tokens

    def generate(self, request):
        digest, _ = self.count
        if digest != request_hash(request):
            raise AutomationError("COUNT_REQUEST_MISMATCH")
        # One inbox record is one CLI call. A later round replays the same record (a repair
        # resumed after its next round was answered): it is recorded and priced once.
        first = (
            self.state.db.execute(
                "SELECT 1 FROM spending WHERE request_hash = ?", (digest,)
            ).fetchone()
            is None
        )
        if first:
            with self.state.db:
                self.state.db.execute(
                    "INSERT INTO spending(kind, request_hash, estimated_usd, "
                    "attempted_at) VALUES (?, ?, ?, ?)",
                    (self.kind, digest, "0", datetime.now(UTC).isoformat()),
                )
        reply = self._call("generate", request)
        if first:
            self.result.charged_usd += charge_estimate(request.model, reply.usage)
        return reply


def _pause(result: "RunResult", exc: plan_route.PlanPaused, where: str) -> None:
    """Record why the plan route stopped asking; only the first blocking reply is reported."""
    if isinstance(exc, plan_route.NeedsModel):
        if exc.request_hash not in result.needs_model:
            result.needs_model.append(exc.request_hash)
    elif isinstance(exc, plan_route.PlanCapReached):
        result.plan_cap = True
    elif isinstance(exc, plan_route.PlanBlocked) and result.plan_blocked is None:
        result.plan_blocked = exc.error
        result.failures.append(f"{where}: {exc.error.code}: {plan_route.pause_message(exc.error)}")


@dataclass(frozen=True)
class _FollowUpPlan:
    """What the fact check and repair of an existing draft read, rebuilt from its verified files
    when a plan-route run resumes them (C3)."""

    story: object
    snapshot_dir: Path
    snapshot: object
    brief: object
    paths: object


class _RecordedGeneration:
    def __init__(self, budget: _Budget, state: State, repo: str, revision: str):
        self.budget, self.state, self.repo, self.revision = budget, state, repo, revision

    def count_input_tokens(self, request):
        self.tokens = self.budget.count_input_tokens(request)
        return self.tokens

    def generate(self, request):
        self.state.attempt(
            self.repo,
            self.revision,
            request_hash(request),
            asdict(request),
            self.tokens,
            counted_estimate(request.model, self.tokens, request.max_tokens).max_cost_usd,
        )
        try:
            reply = self.budget.generate(request)
        except DraftingError as exc:
            if exc.code == DraftingErrorCode.PROVIDER_USAGE_LIMIT:
                self.state.withdraw(self.repo, self.revision)  # not processed, not billed
            raise
        # Raw output is not success. Every recovery runs the original parser/checks again.
        self.state.responded(self.repo, self.revision, asdict(reply))
        return reply


class _RecoveredGeneration:
    def __init__(self, row):
        self.row = row

    def count_input_tokens(self, request):
        self._check(request)
        return self.row["input_tokens"]

    def _check(self, request):
        if request_hash(request) != self.row["request_hash"]:
            raise AutomationError("ATTEMPT_IDENTITY_MISMATCH")

    def generate(self, request):
        self._check(request)
        value = json.loads(self.row["reply_json"])
        value["usage"] = Usage(**value["usage"])
        value["texts"] = tuple(value["texts"])
        return ModelReply(**value)


def _repair(config, budget, result, plan, snapshots) -> None:
    """Auto-repair a new draft (`repair`): free fixes, then at most 2 paid rounds through the
    run's budget. CLEAN publishes the repaired bundle the review page offers instead; SHELVED
    keeps the draft off the page and tells the owner why. Runs once per draft."""
    sid = plan.story.story_id
    if repair.record_dir(config.drafts, sid).exists():
        return
    response = parse_response((plan.paths.draft / "response.json").read_bytes())
    check = factcheck.load(config.state, sid)
    if check is not None and check.get("draft") != plan.paths.draft.name:
        check = None
    records = []
    for directory in snapshots:
        snapshot = load_verified_snapshot(directory)
        if (snapshot.source_url, snapshot.revision_sha) == (
            plan.snapshot.source_url,
            plan.snapshot.revision_sha,
        ):
            records += [Record(s.path, tuple(s.lines)) for s in snapshot.sources]
    budget.kind = "repair"
    before = result.estimated_usd
    outcome = repair.repair(
        plan.brief, response, tuple(records), check, plan.snapshot, budget, config.model
    )
    if outcome.status == repair.NOT_NEEDED:
        return
    final = None
    if outcome.status == repair.CLEAN:
        data = outcome.response.model_dump(mode="json")
        label = data["generator"]["label"]
        data["generator"]["label"] = (label[:80] + " | auto-repaired")[:100]
        raw = repair.raw(data)
        out = repair.repaired_dir(config.drafts, sid, raw)
        if not out.exists():
            build_from_response(prepare_build(plan.snapshot_dir, plan.paths.brief), raw, out)
        final = out.name
        if outcome.fact_check is not None:
            outcome.fact_check["draft"] = final
    repair.save_record(config.drafts, sid, outcome.record(plan.paths.draft.name, final))
    cost = (
        f"reserved ${outcome.reserved_usd:.4f}, list price ${outcome.charged_usd:.4f} "
        f"over {outcome.model_rounds} model round(s)"
    )
    result.repairs.append(
        f"{sid[:12]} {outcome.status}: {'; '.join(outcome.free) or 'no free fix'}; {cost}"
    )
    if outcome.status == repair.CLEAN:
        # The fact check's flags were on words the repair replaced and re-checked.
        flags = [f for f in result.failures if f.startswith("fact check: S")]
        result.failures = [f for f in result.failures if f not in flags]
        if flags:
            result.notes.append(f"repair: fixed {len(flags)} fact-check flag(s) without an edit")
        result.statuses.append("AUTO_REPAIRED")
    if outcome.status == repair.SHELVED:
        reasons = "; ".join(outcome.reasons)
        if any("BUDGET_EXCEEDED" in r for r in outcome.reasons):
            reasons += (
                f" (max_cost_usd ${budget.cap} for this run; ${before:.4f} was already reserved "
                "before repair)"
            )
        result.shelved.append(f"{sid[:12]}: {reasons}")
        result.statuses.append("SHELVED")


def _available(config: Config, set_aside: frozenset = frozenset()):
    return [
        item
        for item in list_backlog(config.preferences, config.backlog)
        if (item.story.story_id, item.story.latest.manifest_sha256) not in set_aside
    ]


def _waiting_repositories(config: Config) -> frozenset[str]:
    """Repositories that have a draft the review page lists as waiting for the owner."""
    from shipyap.automation import review as review_page  # it imports this module

    ids = set(review_page.waiting(config))
    if not ids:
        return frozenset()
    stories = list_backlog(config.preferences, config.backlog, include_all=True)
    return frozenset(item.story.repo_id for item in stories if item.story.story_id in ids)


def one_per_repository(available, busy: frozenset[str]) -> frozenset[tuple[str, str]]:
    """At most one draft per repository in a review batch: the available stories of a repository
    that already has a draft waiting for review are held until that draft is decided."""
    return frozenset(
        (item.story.story_id, item.story.latest.manifest_sha256)
        for item in available
        if item.story.repo_id in busy
    )


# Bumped when source selection changes, so a re-examined commit gets a fresh snapshot directory
# while snapshots that existing drafts point at stay where they are.
SELECTION_VERSION = "2"


def _snapshot_path(config: Config, repo: str, revision: str, paths: tuple[str, ...] = ()) -> Path:
    """One directory per repository, commit and exact file selection: a different selection of
    the same commit never reuses (or overwrites) another selection's snapshot."""
    chosen = "\n".join(sorted(paths))
    key = hashlib.sha256(
        f"{repo}:{revision}:selection-{SELECTION_VERSION}:{chosen}".encode()
    ).hexdigest()
    return config.snapshots / key


def _findings_dir(config: Config, snapshot: Path, fresh: bool) -> Path:
    """Where story-generate writes for `snapshot`: a new directory for a fresh reading (a
    re-examined commit is read again without touching the first reading's files), the latest
    one when recovering a stored reply."""
    base = config.state / (snapshot.name + "-findings")
    existing = [base] + [base.with_name(f"{base.name}-{n}") for n in range(2, 100)]
    if fresh:
        return next(p for p in existing if not p.exists())
    present = [p for p in existing if p.exists()]
    return present[-1] if present else base


def _examine(config, state, budget, result, repo, revision, snapshot, now, allow_paid, row=None):
    if row is None:
        out = _findings_dir(config, snapshot, fresh=True)
        state.set_findings_dir(repo, revision, out)  # recovery uses exactly this directory
    else:
        out = state.findings_dir(repo, revision) or _findings_dir(config, snapshot, fresh=False)
    # A FAILED attempt keeps its complete paid reply, so it is replayed offline exactly like a
    # RESPONDED one (same request hash, same pinned snapshot, no provider request). Only an
    # attempt with no stored reply (UNCERTAIN: the request may or may not have been billed)
    # needs the owner.
    recoverable = row is not None and (
        row["status"] == "RESPONDED" or (row["status"] == "FAILED" and row["reply_json"])
    )
    if row is not None and not recoverable:
        raise AutomationError("GENERATION_" + row["status"] + "_OWNER_INTERVENTION")
    if row is not None and out.exists():
        # Only story-generate publishes this directory, after parsing and context checks.
        discovery = run_discovery(
            config.preferences, config.backlog, [snapshot], [out / "findings-01.json"], now
        )
        proposed = discovery.snapshots[0].findings_supplied
        refused = discovery.refused
        reasons = discovery_refusals(discovery)
    else:
        plan = plan_story_generation(
            config.preferences,
            config.backlog,
            [snapshot],
            out,
            model=config.model,
            budget=config.max_cost_usd,
        )
        if not plan.targets:
            raise AutomationError("NO_ELIGIBLE_CONTEXT")
        if row is not None:
            saved = ModelRequest(**json.loads(row["request_json"]))
            plan = replace(
                plan, model=saved.model, targets=(replace(plan.targets[0], request=saved),)
            )
            drafter = _RecoveredGeneration(row)
            # Already paid: a reduced cap must not prevent offline recovery.
            plan = replace(plan, budget_usd=Decimal(row["estimated_usd"]))
        else:
            if not allow_paid:
                raise AutomationError("PAID_OPT_IN_REQUIRED")
            drafter = _RecordedGeneration(budget, state, repo, revision)
        budget.kind = "discovery"
        try:
            generated = run_story_generation(
                plan, drafter, config.preferences, config.backlog, out, now
            )
        except StoryGenerationFailed as exc:
            pending_row = state.pending(repo)
            if (
                not exc.findings_written
                and isinstance(exc.cause, (DraftingError, StoryError))
                and pending_row is not None
                and pending_row["status"] == "RESPONDED"
            ):
                state.failed(repo, revision)
            raise
        discovery = generated.discovery
        proposed = generated.outcomes[0].proposed
        for key, normalised in generated.outcomes[0].normalised:
            # Not stored with the story (findings v1 is unchanged); the dropped sentence never
            # reaches a draft. `pros eval` shows the sentence itself.
            result.notes += [f"{repo}: story {key}: {q}" for q in normalised.review_questions]
        refused = generated.refused  # includes findings dropped for breaking the schema
        reasons = generated.refusals()
    result.new_candidates += discovery.count(RecordOutcome.NEW)
    state.complete(repo, revision, "NO_FINDINGS" if proposed == 0 else "COMPLETED")
    result.evidence_examined += 1
    if refused:
        result.failures.append(f"{repo}: FINDINGS_REFUSED ({refused})")
        result.refusals += [f"{repo}: {key}: {reason}" for key, reason in reasons]
    if proposed == 0 or not discovery.count(RecordOutcome.NEW):
        result.statuses.append("EXAMINED_NO_STORY")


def run(
    config: Config,
    transport: Transport,
    *,
    allow_paid: bool = False,
    model_factory: Callable[[], Drafter] | None = None,
    now: datetime | None = None,
    reexamine: tuple[str, ...] = (),
    retry_now: bool = False,
    resume: bool = False,
) -> RunResult:
    now = now or datetime.now(UTC)
    if (config.workspace_root / STOP_FILE).exists():
        # The owner's off switch: nothing is read, sent or written while it exists.
        return RunResult(statuses=["STOPPED"])
    if config.provider == "chatgpt-plan":
        return RunResult(
            statuses=["NEEDS_ATTENTION"],
            failures=[
                "PROVIDER_NOT_IMPLEMENTED: provider chatgpt-plan is reserved and not built yet; "
                "use anthropic-api or claude-plan in pros.toml. Nothing was read or sent"
            ],
        )
    if config.plan_route and allow_paid:
        # The plan route never uses API credits; the paid flag would only mislead.
        raise AutomationError("ALLOW_PAID_NOT_USED_BY_PLAN_ROUTE")
    if resume and not config.plan_route:
        raise AutomationError("RESUME_NEEDS_PLAN_ROUTE")
    for directory in (config.state, config.snapshots, config.drafts):
        directory.mkdir(parents=True, exist_ok=True)
    with run_lock(config.state / "run-lock.sqlite"):
        state = State(config.state / "automation.sqlite")
        try:
            if config.plan_route:
                return _run_plan(config, transport, state, now, reexamine, retry_now, resume)
            return _run_locked(
                config,
                transport,
                state,
                allow_paid,
                model_factory or _production_model,
                now,
                reexamine,
                retry_now,
            )
        finally:
            state.close()


def _no_repositories(config: Config, why: str) -> RunResult:
    """A fresh workspace, or every repository off: nothing to read, one thing to do."""
    return RunResult(
        statuses=["NO_REPOSITORIES"],
        failures=[
            f"NO_REPOSITORIES: {why}. Add one: shipyap repo set --repo OWNER/REPO --mode focus "
            f"--db {config.preferences}"
        ],
    )


def _production_model() -> Drafter:
    from shipyap.drafting.provider import AnthropicDrafter, load_api_key

    return AnthropicDrafter(load_api_key())


def _run_locked(config, transport, state, allow_paid, factory, now, reexamine=(), retry_now=False):
    held = _held(state, now, allow_paid, retry_now)
    if held is not None:
        return held
    result = _run_unheld(config, transport, state, allow_paid, factory, now, reexamine)
    if result.usage_limit is not None:
        # One notification per reset period: later timer runs send nothing until then.
        until = result.usage_limit.resets_at or now + USAGE_LIMIT_HOLD
        state.hold(DraftingErrorCode.PROVIDER_USAGE_LIMIT, _utc(max(until, now)), _utc(now))
        result.statuses.insert(0, "USAGE_LIMIT_REACHED")
    elif retry_now and allow_paid:
        state.release()
    return result


def _held(state, now, allow_paid, retry_now) -> RunResult | None:
    """A paid run during a usage-limit hold sends nothing and tells nobody again; the reason
    stays in last-run.txt. A free run sends no model request, so it is never held."""
    if not allow_paid:
        return None
    row = state.holding(_utc(now))
    if row is None or retry_now:
        return None
    until = row["until"].replace("T", " ").removesuffix("Z")[:16]
    return RunResult(
        statuses=["USAGE_LIMIT_WAIT"],
        notes=[
            f"draft: the Anthropic API usage limit was reached on {row['since'][:10]}; this run "
            f"read, sent and spent nothing, and paid runs wait until {until} UTC. Raised the "
            "limit in the Anthropic Console already? Run pros run with --allow-paid --retry-now"
        ],
    )


def _run_plan(config, transport, state, now, reexamine, retry_now, resume) -> RunResult:
    """One round of the plan route (C3): the night window, the sign-in and limit holds, then
    either the follow-up of a draft that waits for replies or the usual run, with the outbox
    drafter in place of the API. It never constructs the API adapter or reads a key."""
    if not plan_route.in_window(config.plan_window, now, config.utc_offset):
        return RunResult(
            statuses=["PLAN_WINDOW_WAIT"],
            notes=[
                f"plan: outside plan_window {config.plan_window} (your clock, UTC"
                f"{config.utc_offset}); nothing was read or sent"
            ],
        )
    held = _plan_held(config, state, now, retry_now)
    if held is not None:
        return held
    if resume and not plan_route.answered_all(config.workspace_root):
        raise AutomationError("PLAN_REPLIES_MISSING")
    drafter = plan_route.PlanDrafter(
        config.workspace_root,
        now,
        config.utc_offset,
        config.plan_calls_per_day,
        config.plan_timeout_seconds,
    )
    drafter.start()
    pending = plan_route.load_follow_up(config.state)
    if pending is not None:
        offline = None if resume else _offline_follow_up(config, transport, state, now)
        result = offline or _run_follow_up(config, state, lambda: drafter, pending)
    else:
        result = _run_unheld(
            config, transport, state, True, lambda: drafter, now, reexamine, True, resume
        )
    blocked = result.plan_blocked
    if blocked is not None and blocked.code == DraftingErrorCode.PLAN_USAGE_LIMIT:
        until = blocked.resets_at or now + plan_route.PLAN_LIMIT_HOLD
        state.hold(blocked.code, _utc(max(until, now)), _utc(now))
        result.statuses.insert(0, "USAGE_LIMIT_REACHED")
    elif blocked is not None and blocked.code in (
        DraftingErrorCode.PLAN_SIGNIN_REQUIRED,
        DraftingErrorCode.PLAN_NOT_SUBSCRIPTION,
    ):
        state.hold(blocked.code, _utc(now + plan_route.SIGN_IN_HOLD), _utc(now))
        result.statuses.insert(0, "SIGN_IN_REQUIRED")
    elif retry_now:
        state.release(plan=True)
    _summarise(config, result, now, resume, drafter.needed)
    return result


_SUMMED = ("failures", "refusals", "repairs", "shelved", "notes")


def _summarise(config, result: RunResult, now: datetime, resume: bool, asked: list[str]) -> None:
    """The plan run as one run: a `pros run` and every `--resume` round after it, until a round
    needs no more replies. Kept in automation/plan-run.json between rounds, so last-run.txt
    reports every draft, call, list-price amount and note of the run, not one round's."""
    series = plan_route.load_series(config.state) if resume else None
    series = series or {
        "series_version": "1",
        "started_at": _utc(now),
        "rounds": 0,
        "asked": [],
        "drafts_created": 0,
        "charged_usd": "0",
        "draft_story": "",
        **{key: [] for key in _SUMMED},
    }
    series["rounds"] += 1
    series["asked"] = sorted(set(series["asked"]) | set(asked))
    series["drafts_created"] += result.drafts_created
    series["charged_usd"] = str(Decimal(series["charged_usd"]) + result.charged_usd)
    series["draft_story"] = result.draft_story or series["draft_story"]
    for key in _SUMMED:
        series[key] += [line for line in getattr(result, key) if line not in series[key]]
    series["statuses"] = list(result.statuses)
    series["calls"] = plan_route.calls_made(config.workspace_root, series["asked"])
    if result.needs_model:
        plan_route.save_series(config.state, series)
    else:
        plan_route.clear_series(config.state)
    result.summary = series


def _plan_held(config, state, now, retry_now) -> RunResult | None:
    """The plan route's holds (C3). A sign-in hold ends as soon as the wrapper has seen a good
    subscription sign-in after it began; a limit hold at its reset. Nothing is told again."""
    row = state.holding(_utc(now), plan=True)
    if row is None or retry_now:
        return None
    if row["code"] != DraftingErrorCode.PLAN_USAGE_LIMIT:
        seen = plan_route.signed_in_since(config.workspace_root)
        if seen is not None and _utc(seen) > row["since"]:
            state.release(plan=True)
            return None
        return RunResult(
            statuses=["SIGN_IN_WAIT"],
            notes=[
                f"plan: Claude Code has not been signed in with your Claude subscription since "
                f"{row['since'][:16].replace('T', ' ')} UTC ({row['code']}); this run read and "
                "sent nothing. Run `claude` once and sign in; the next run continues by itself"
            ],
        )
    until = row["until"].replace("T", " ").removesuffix("Z")[:16]
    return RunResult(
        statuses=["USAGE_LIMIT_WAIT"],
        notes=[
            f"plan: the Claude plan usage limit was reached on {row['since'][:10]}; this run read "
            f"and sent nothing, and runs wait until {until} UTC. To try earlier: pros run "
            "--retry-now"
        ],
    )


def _run_follow_up(config, state, factory, pending) -> RunResult:
    """The plan route resumes a draft's fact check and repair (C3) from its verified files,
    and does nothing else this round: no repository is read and no new draft is planned."""
    sid, snapshot_name = pending
    result = RunResult()
    budget = _PlanBudget(config, state, factory, result)
    paths = story_paths(config.drafts, sid)
    try:
        snapshots = _usable_snapshots(config, state, result)
        snapshot_dir = config.snapshots / snapshot_name
        if snapshot_dir.resolve() not in {s.resolve() for s in snapshots}:
            raise AutomationError("FOLLOW_UP_SNAPSHOT_MISSING")
        prepared = prepare_build(snapshot_dir, paths.brief)
        with StoryBacklog.open(config.backlog, create=False) as backlog:
            story = next((s for s in backlog.stories() if s.story_id == sid), None)
        if story is None:
            raise AutomationError("FOLLOW_UP_STORY_MISSING")
        plan = _FollowUpPlan(story, snapshot_dir, prepared.snapshot, prepared.brief, paths)
        _follow_up(config, budget, result, plan, snapshots, True, resumed=True)
    except plan_route.PlanPaused as exc:
        _pause(result, exc, "draft")
        _hold_back_verdicts(result)
        result.follow_up_pending = True
    except _ERRORS as exc:
        result.failures.append(f"draft: {_code(exc, drafted=True)}")
        plan_route.clear_follow_up(config.state)
    else:
        plan_route.clear_follow_up(config.state)
        result.checked_story = sid
        result.draft_paths.append(paths.draft)
        result.statuses.append("DRAFT_CHECKED")
    return _finish(result)


_VERDICT_LINE = ("fact check: S", "fact check: not verifiable", "fact check: no sentence flagged")


def _hold_back_verdicts(result: RunResult) -> None:
    """Plan route: the fact check's verdict lines wait for the round that finishes the draft's
    repair (they are re-read from the saved check there), so a flag the repair clears is never
    reported. Other fact-check failures stay: nothing else would report them."""
    result.failures = [f for f in result.failures if not f.startswith(_VERDICT_LINE)]
    result.notes = [n for n in result.notes if not n.startswith(_VERDICT_LINE)]


def _finish(result: RunResult) -> RunResult:
    """The run's closing statuses. The plan lines never appear on the anthropic-api route."""
    if result.plan_cap:
        result.notes.append(
            "plan: plan_calls_per_day reached for today (your clock); the rest waits for "
            "tomorrow, or raise plan_calls_per_day in pros.toml"
        )
        result.statuses.append("PLAN_CAP_REACHED")
    if result.needs_model:
        result.statuses.insert(0, "NEEDS_MODEL")
    if result.temporary:
        result.statuses.append("GITHUB_RETRY_LATER")
    if result.failures:
        result.statuses.append("NEEDS_ATTENTION")
    if not result.statuses:
        result.statuses.append("NEW_STORIES_RECORDED" if result.new_candidates else "NO_CHANGES")
    return result


def _usable_snapshots(config, state, result) -> list[Path]:
    # Existing snapshots can be supplied by choosing their parent as config.snapshots.
    snapshots = list(
        dict.fromkeys(
            [
                *state.snapshots(),
                *sorted(
                    p
                    for p in config.snapshots.iterdir()
                    if p.is_dir() and (p / "manifest.json").is_file()
                ),
            ]
        )
    )
    usable = []
    for snapshot in snapshots:
        try:
            if snapshot.resolve().parent != config.snapshots:
                raise AutomationError("SNAPSHOT_OUTSIDE_CONFIGURED_DIRECTORY")
            if load_verified_snapshot(snapshot).workspace_id != config.workspace_id:
                raise AutomationError("SNAPSHOT_WORKSPACE_MISMATCH")
            usable.append(snapshot)
        except _ERRORS as exc:
            result.failures.append(f"snapshot {snapshot.name}: {_code(exc)}")
    return usable


def _follow_up(config, budget, result, plan, snapshots, may_call, resumed=False) -> None:
    """A new draft's fact check, then its auto-repair (each runs once per draft). `resumed`
    (plan route only): the check ran in an earlier round, so its saved verdicts are reported
    here, where the repair that may clear them also runs."""
    if may_call:
        previous_check = factcheck.load(config.state, plan.story.story_id)
        check_path = config.state / factcheck.DIRECTORY / f"{plan.story.story_id}.json"
        if previous_check is None and not check_path.exists():
            _fact_check(config, budget, result, plan)
        else:
            from shipyap.review.required import completed_fact_check

            response = parse_response((plan.paths.draft / "response.json").read_bytes())
            if (
                not isinstance(previous_check, dict)
                or previous_check.get("draft") != plan.paths.draft.name
                or not completed_fact_check(previous_check, response)
            ):
                result.failures.append(
                    "fact check: existing record is invalid or belongs to another "
                    "draft; it was preserved and approval is blocked"
                )
            elif resumed:
                _report_fact_check(
                    result,
                    [
                        factcheck.Verdict(
                            v["segment_id"], v["verdict"], v["reason"], tuple(v.get("refs", ()))
                        )
                        for v in previous_check["verdicts"]
                    ],
                )
    budget.fact_check_hold = Decimal(0)
    if may_call:
        _repair(config, budget, result, plan, snapshots)


# The connection itself failed, so a model call would fail too. A rate limit or a server error is
# GitHub's own and says nothing about it.
OFFLINE_CODES = frozenset({str(IngestErrorCode.NETWORK_ERROR), str(IngestErrorCode.TIMEOUT)})
OFFLINE_NOTE = "offline: no model call was made; waiting work continues on the next run"


def _retry_later(result: RunResult, repo: str, exc: IngestionError) -> None:
    result.temporary.append(f"{repo}: {exc.code}")
    result.notes.append(f"github: {repo}: {exc.code}; the next run retries it")


def _record_outage(config, result, tracked, reached, unreached, now, *, new_run) -> None:
    try:
        result.outage = outage.update(
            config.state, tracked, reached, unreached, now, config.utc_offset, new_run=new_run
        )
    except OSError:
        # Without the record a long outage could stay quiet for ever, so this one is loud.
        result.failures.append(f"github: OUTAGE_RECORD_UNWRITABLE: {outage.RECORD}")
    if result.outage:
        result.notes.append(result.outage)


def _offline_follow_up(config, transport, state, now) -> RunResult | None:
    """A draft's fact check or repair continues in a new run, which reads no repository: check
    GitHub first, so an offline run asks for no model call. None: online (or nothing to check)."""
    if not config.preferences.is_file():
        return None
    with RepositoryPreferences.open(config.preferences, create=False) as preferences:
        repos = sorted(r.repo_id for r in preferences.eligible())
    result = RunResult(follow_up_pending=True)
    unreached: dict[str, str] = {}
    for repo in repos:
        try:
            select_sources(repo, state.cursor(repo), transport)
        except IngestionError as exc:
            if str(exc.code) in OFFLINE_CODES:
                unreached[repo] = str(exc.code)
                _retry_later(result, repo, exc)
                continue
        except _ERRORS:
            pass
        return None
    if not unreached:
        return None
    _record_outage(config, result, set(repos), set(), unreached, now, new_run=True)
    result.notes.append(OFFLINE_NOTE)
    return _finish(result)


def _run_unheld(
    config, transport, state, allow_paid, factory, now, reexamine=(), plan=False, resume=False
):
    drafts_this_week = _paid_drafts_this_week(state, now)
    if config.max_new_drafts and drafts_this_week >= config.weekly_draft_cap:
        # Checked before anything is read or sent: discovery is paid too, and a run that cannot
        # draft must not spend on finding stories it cannot use. (max_new_drafts = 0 is the
        # owner's discovery-only choice and is not stopped here.)
        return RunResult(
            statuses=["WEEKLY_CAP_REACHED"],
            notes=[
                f"draft: weekly cap reached ({drafts_this_week} of {config.weekly_draft_cap} paid "
                "drafts this week); nothing was read, sent or spent. Stories wait in the backlog "
                "until Monday 00:00 UTC, or raise weekly_draft_cap in pros.toml"
            ],
        )
    if not config.preferences.is_file():
        return _no_repositories(config, "no repository is tracked yet")
    with RepositoryPreferences.open(config.preferences, create=False) as preferences:
        repos = sorted(preferences.eligible(), key=lambda r: (r.mode != Mode.FOCUS, r.repo_id))
    if not repos:
        return _no_repositories(config, "no repository is enabled (focus or occasional)")
    with StoryBacklog.open(config.backlog, create=True) as backlog:
        stories = backlog.stories()
    for repo_id in reexamine:
        if repo_id not in {r.repo_id for r in repos}:
            raise AutomationError("REEXAMINE_REPO_NOT_FOCUS_OR_OCCASIONAL")
        if not allow_paid:
            raise AutomationError("REEXAMINE_NEEDS_PAID_OPT_IN")
        waiting = [
            (story.story_id, story.latest.manifest_sha256)
            for story in stories
            if story.repo_id == repo_id and story.state == StoryState.AVAILABLE
        ]
        try:
            state.reexamine(repo_id, waiting, now.strftime("%Y%m%dT%H%M%SZ"))
        except ValueError:
            raise AutomationError("REEXAMINE_BLOCKED_BY_UNFINISHED_ATTEMPT") from None
    set_aside = frozenset(state.set_aside())
    result = RunResult()
    initial_ids = {item.story.story_id for item in _available(config, set_aside)}
    result.existing_available = len(initial_ids)
    budget = (_PlanBudget if plan else _Budget)(config, state, factory, result)
    tracked = {repo.repo_id for repo in repos}
    reached: set[str] = set()
    unreached: dict[str, str] = {}
    for repo in repos:
        if result.usage_limit is not None or result.plan_blocked is not None:
            break  # every further request would be refused the same way
        result.repositories_inspected += 1
        try:
            pending = state.pending(repo.repo_id)
            if pending is not None:
                revision = pending["revision"]
                snapshot = state.snapshot_dir(repo.repo_id, revision) or _snapshot_path(
                    config, repo.repo_id, revision
                )
                _examine(
                    config,
                    state,
                    budget,
                    result,
                    repo.repo_id,
                    revision,
                    snapshot,
                    now,
                    allow_paid,
                    pending,
                )
                continue
            selection = select_sources(repo.repo_id, state.cursor(repo.repo_id), transport)
            reached.add(repo.repo_id)
            if selection.unchanged:
                continue
            if not selection.paths:
                state.complete(repo.repo_id, selection.revision)
                result.evidence_examined += 1
                result.statuses.append("EXAMINED_NO_STORY")
                continue
            snapshot = _snapshot_path(config, repo.repo_id, selection.revision, selection.paths)
            if not snapshot.exists():
                allowed = parse_allow_repo(repo.repo_id)
                request = IngestionRequest(
                    request_version="1",
                    workspace_id=config.workspace_id,
                    owner=allowed.owner,
                    repo=allowed.repo,
                    revision_sha=selection.revision,
                    paths=selection.paths,
                )
                run_ingestion(request, allowed, snapshot, transport)
            verified = load_verified_snapshot(snapshot)
            if (
                verified.workspace_id != config.workspace_id
                or verified.revision_sha != selection.revision
                or verified.source_url != f"https://github.com/{repo.repo_id}"
            ):
                raise AutomationError("SNAPSHOT_IDENTITY_MISMATCH")
            state.remember(repo.repo_id, selection.revision, snapshot)
            _examine(
                config,
                state,
                budget,
                result,
                repo.repo_id,
                selection.revision,
                snapshot,
                now,
                allow_paid,
            )
        except plan_route.PlanPaused as exc:  # the plan route only
            _pause(result, exc, repo.repo_id)
        except _ERRORS as exc:
            if isinstance(exc, IngestionError) and exc.retryable:
                # Nothing was recorded for this repository: the next run reads the same evidence.
                reached.discard(repo.repo_id)
                unreached[repo.repo_id] = str(exc.code)
                _retry_later(result, repo.repo_id, exc)
            else:
                result.failures.append(f"{repo.repo_id}: {_code(exc)}")
    _record_outage(config, result, tracked, reached, unreached, now, new_run=not resume)
    if unreached and not reached and set(unreached.values()) <= OFFLINE_CODES:
        result.notes.append(OFFLINE_NOTE)
        return _finish(result)
    snapshots = _usable_snapshots(config, state, result)
    result.snapshots = snapshots
    waiting = _available(config, set_aside)
    held = frozenset()
    if config.max_new_drafts and waiting and result.usage_limit is None:
        held = one_per_repository(waiting, _waiting_repositories(config))
        if held:
            repos = sorted({i.story.repo_id for i in waiting if i.story.story_id in dict(held)})
            result.notes.append(
                f"draft: {', '.join(repos)} already has a draft waiting for review; its other "
                "stories wait until you approve or reject it (one draft per repository)"
            )
        waiting = [
            i for i in waiting if (i.story.story_id, i.story.latest.manifest_sha256) not in held
        ]
    if (
        config.max_new_drafts
        and waiting
        and result.usage_limit is None
        and result.plan_blocked is None
    ):
        try:
            plan = plan_story_draft(
                config.preferences,
                config.backlog,
                snapshots,
                config.drafts,
                model=config.model,
                budget=config.max_cost_usd,
                authors=config.authors,
                exclude=set_aside | held,
                **_rotation_arguments(config),
                **_closing_arguments(config),
            )
            if plan is not None:
                if plan.state in (OutputState.FRESH, OutputState.BRIEF_READY):
                    if not allow_paid:
                        raise AutomationError("PAID_OPT_IN_REQUIRED")
                    budget.kind = "draft"
                    budget.draft_snapshot = plan.snapshot
                    drafted = run_story_draft(plan, budget, config.backlog, now)
                    budget.draft_snapshot = None
                else:
                    drafted = recover_story_draft(plan, config.backlog, now)
                kept = plan.paths.response / "response.json"
                if kept.is_file():  # what the parser was given instead of the kept reply
                    repaired = checked_input(kept.read_bytes(), plan.brief).changes
                    result.notes += [f"draft: repaired before checks: {c}" for c in repaired]
                result.drafts_created = int(drafted.draft_status != DraftStatus.NO_POST)
                result.draft_paths.append(plan.paths.draft)
                if result.drafts_created:
                    result.draft_story = plan.story.story_id
                    result.notes.extend(_style_notes(plan, config))
                    _record_rotation(config, plan, result)
                    try:
                        _follow_up(config, budget, result, plan, snapshots, allow_paid)
                    except plan_route.PlanPaused as exc:  # the plan route only
                        # The draft exists; its fact check and repair finish in later rounds.
                        _pause(result, exc, "draft")
                        _hold_back_verdicts(result)
                        budget.fact_check_hold = Decimal(0)
                        plan_route.save_follow_up(
                            config.state, plan.story.story_id, plan.snapshot_dir.name
                        )
                        result.follow_up_pending = True
                    result.statuses.append(
                        "BACKLOG_DRAFTED"
                        if plan.story.story_id in initial_ids
                        else "NEW_STORY_DRAFTED"
                    )
                if drafted.draft_status != DraftStatus.READY_FOR_REVIEW:
                    result.statuses.append(drafted.draft_status.value)
        except plan_route.PlanPaused as exc:  # the plan route only
            _pause(result, exc, "draft")
        except _ERRORS as exc:
            result.failures.append(f"draft: {_code(exc)}")
    return _finish(result)
