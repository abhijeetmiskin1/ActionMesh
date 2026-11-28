"""Understanding: what the user meant, in the context of what just happened.

Deterministic by design. Every capability here — intent detection, ordinal and
demonstrative reference resolution, decomposition into steps, and the sentences that get
said back — runs without a model, so the product works on a laptop with no credentials
and no network, and so a model can be added as a *proposal source* rather than as the
thing holding the conversation together.

The rule that shapes all of it: a reference resolves to something the user was **shown**.
"Stop the second one" works because the previous answer listed two things; it does not
work by guessing at a process, and it never becomes an approval.
"""

from __future__ import annotations

import json
import re
import shlex
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from actionmesh.agent.apps import MAC_APP_ACTION, MAC_APP_STATUS, MAC_APPS
from actionmesh.agent.connectors import DRIVE_SEARCH, GITHUB_ISSUES, GITHUB_REPOS
from actionmesh.core.intent_compiler import resume_intent
from actionmesh.core.planner import Plan, Planner
from actionmesh.voiceos.arena import Claim
from actionmesh.voiceos.models import Conversation, GoalBinding, TaskSession, TaskStep
from actionmesh.voiceos.targeting import TargetChoice, describe_choice
from actionmesh.voiceos.tasks import TaskTemplate, match_template
from actionmesh.voiceos.website_workflows import (
    BOOKING_SUBMIT_ACTION,
    ORDER_PLACE_ACTION,
    clarification_field,
    clarification_prompt,
    extract_website_fields,
    match_website_intent,
    resolve_template,
    substitute,
)

_SERVICE_PAGES = {
    "github": "https://github.com/",
    "google workspace": "https://workspace.google.com/",
    "google drive": "https://drive.google.com/",
    "google docs": "https://docs.google.com/document/",
    "google sheets": "https://docs.google.com/spreadsheets/",
    "google slides": "https://docs.google.com/presentation/",
    "gmail": "https://mail.google.com/",
    "google calendar": "https://calendar.google.com/",
}

def _browser_url(request: str) -> str | None:
    service = re.fullmatch(r"(?:open|launch)\s+(?:the\s+)?([\w ]+)[.?!]?", request, re.I)
    if service and (url := _SERVICE_PAGES.get(service[1].strip().lower())):
        return url
    browser = re.fullmatch(
        r"(?:open|launch)\s+(?:(?:the\s+)?(?:browser|brawser|brower|broswer)"
        r"(?:\s+(?:to\s+)?(?P<target>https?://\S+)|[.?!])?|(?P<url>https?://\S+))",
        request, re.I,
    )
    if browser:
        return browser.group("target") or browser.group("url") or "https://duckduckgo.com/"
    return None


#: How a remembered item is addressed, so "the second server" can find it.
_REFERENCE_ORDINAL = re.compile(
    r"(?:the\s+|that\s+|this\s+)?(?:first|second|third|fourth|fifth|last|\d+(?:st|nd|rd|th)?)\s+"
    r"(server|process|project|editor|file|one)\b",
    re.I,
)
_ORDINAL_WORDS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "last": -1,
    "1st": 1, "2nd": 2, "3rd": 3, "4th": 4, "5th": 5,
}
_STATUS = re.compile(r"^\s*(?:what(?:'s| is) )?(?:the |my |our )?status\b|^\s*what are you doing", re.I)
_STOP = re.compile(r"^\s*(?:stop|cancel|abort)\b", re.I)
_CLEAR = re.compile(r"^\s*(?:clear|forget|reset)\b[^.]{0,40}\b(?:history|conversation|context|memory)\b", re.I)
#: Verbs that begin a command. A reply to a clarification question that starts with
#: one of these is a change of direction, not a value for the slot being asked about.
_COMMAND_VERBS: frozenset[str] = frozenset(
    {
        "clear", "forget", "reset", "stop", "cancel", "never", "no", "quit",
        "open", "launch", "start", "close", "send", "tell", "message", "text",
        "search", "find", "look", "show", "read", "run", "delete", "remove",
        "schedule", "remind", "notify", "pay", "transfer", "check", "diagnose",
        "switch", "use", "compare", "list", "help",
    }
)
#: "switch to my Mac", "use the Linux workstation". The trailing span is a device
#: name and is resolved by :mod:`actionmesh.voiceos.targeting`; this pattern only
#: decides that the sentence *is* a switch, not that it names a real computer.
_SWITCH = re.compile(
    r"^\s*(?:switch|change|select|use|target|move)\b[^.]{0,24}?\b(?:to|onto)\b\s+(?P<name>.+)$"
    r"|^\s*(?:switch|change|move)\b\s+(?:the\s+)?(?:computer|device|machine|target)\b\s*[:\-]?\s*(?P<bare>.+)$",
    re.I,
)

#: "check my backend", "find the latest error", "why did my app crash". Narrow on
#: purpose: these decide that the sentence is a *diagnosis request*, not that anything
#: should run. The plan they produce is two ordinary registered reads, and the analysis
#: is a separate, explicit step the user can see.
_DIAGNOSE = re.compile(
    r"\bcheck\b[^.]{0,24}?\b(?:my|the|our)\s+(?:backend|server|service|api|app|application)\b"
    r"|\bfind\b[^.]{0,12}?\b(?:the\s+)?(?:latest|last|newest)\s+(?:error|crash|exception|failure)\b"
    r"|\bwhat(?:'s| is|\s+was)\s+the\s+(?:latest|last)\s+(?:error|crash|exception|failure)\b"
    r"|\bwhy\s+(?:did|does|is|was|has)\b[^.]{0,40}?\b(?:crash|crashed|fail|failed|failing|broken|down)\b"
    r"|\b(?:explain|analyse|analyze|diagnose)\b[^.]{0,24}?\b(?:error|crash|failure|logs?)\b"
    r"|\b(?:show|read|get)\b[^.]{0,16}?\b(?:the\s+)?(?:latest\s+)?(?:error|crash)\b[^.]{0,16}?"
    r"\b(?:logs?|from\s+the\s+logs?)\b",
    re.I,
)

#: Names a service when the sentence names one ("check my backend api"). Only used to
#: narrow *which* running server to read the logs of; it never widens a read.
_DIAGNOSE_NAMED = re.compile(
    r"\b(?:of|for|from|on)\s+(?:the\s+)?(?P<name>[A-Za-z][\w.-]{1,40})\b"
    r"(?:\s+(?:server|service|process|backend|app))?",
    re.I,
)

#: The capability that carries a program's log body. Named once here because the
#: diagnosis decomposition is built on exactly this read and nothing else.
_DIAGNOSE_LOG_ACTION = "device.process.logs"
_DIAGNOSE_STATUS_ACTION = "device.server.status"

#: Stop-style references map to the registered capability that acts on them.
_STOP_ACTION = {
    "server": ("device.server.stop", "name"),
    "process": ("device.process.stop", "process_id"),
    "project": ("device.project.status", "project"),
    "file": ("device.file.read", "path"),
}


@dataclass
class Understanding:
    """What VoiceOS decided the request *is*. Still a proposal, never a decision."""

    kind: str
    reply: str
    session: TaskSession | None = None
    notes: tuple[str, ...] = ()
    #: For ``stop``: the execution the user means, if one is active.
    target_execution_id: str = ""
    #: For ``device``: the choice the user asked for. Already validated by the
    #: resolver the caller supplied; a refusal is an ``answer`` with no session.
    target: TargetChoice | None = None
    #: The computer the request is addressed to, after resolution. Written onto
    #: every step of a proposed session so "where did this run?" is answerable.
    device_id: str = ""
    device_name: str = ""
    unresolved: tuple[str, ...] = field(default_factory=tuple)


def _diagnose_name(request: str) -> str:
    """The service a diagnosis request names, if it names one.

    Only ever used as a *filter* for the status read: the status step lists the servers
    this agent launched and this narrows the list to one. A name that matches nothing
    therefore produces an empty observation, which the bind step treats as "nothing to
    read" and denies — it does not become a fabricated target elsewhere on the machine.

    Two sources, in that order of confidence: an explicit "the api-server", and what
    follows "of/for/from/on". A sentence like *"check my backend on Linux"* names no
    service at all — "backend" is the role being checked, and the operating system is
    where — so the result is empty and the status read lists every server instead of
    filtering on a role word that would match nothing.
    """
    for pattern in (_DIAGNOSE_EXPLICIT, _DIAGNOSE_NAMED):
        match = pattern.search(request)
        if match is None:
            continue
        name = match.group("name").strip(" .,:;!?'\"")
        if not name or name.lower() in _NOT_A_SERVICE_NAME:
            continue
        return name
    return ""


#: "the api-server", "the frontend service" — a name with a shape, which is the least
#: ambiguous thing a sentence can offer.
_DIAGNOSE_EXPLICIT = re.compile(
    r"\b(?:the|my|our)\s+(?P<name>[A-Za-z][\w.-]*(?:[-_][\w.-]+)+)\b", re.I
)

#: Words that follow "on/in/for" or name a role without naming a service. Filtering
#: these is what keeps "check my backend on Linux" from filtering a status read by a
#: string that can never match.
_NOT_A_SERVICE_NAME = frozenset(
    {
        "linux", "mac", "macbook", "macos", "windows", "ubuntu", "debian", "fedora",
        "this", "that", "it", "my", "the", "a", "an", "me", "now", "here", "there",
        "backend", "server", "service", "app", "application", "api", "frontend",
        "computer", "machine", "device", "system", "process", "project",
        "error", "crash", "exception", "failure", "log", "logs",
    }
)


class Reasoner:
    """Turns a sentence and a conversation into an intent and, sometimes, a task."""

    def __init__(
        self,
        *,
        planner: Planner,
        known_action: Callable[[str], bool],
        templates: Callable[[], tuple[TaskTemplate, ...]],
        device_id: str = "",
        resolve: Callable[[str], TargetChoice] | None = None,
        local_device_id: Callable[[], str] | None = None,
        compiler: Any = None,
        specialist_ask: Callable[[str, str], str | None] | None = None,
        mission: Any = None,
        definition_for: Callable[[str], Any] | None = None,
    ) -> None:
        self.planner = planner
        self.known_action = known_action
        self.templates = templates
        #: The IntentCompiler, when one is wired. Optional so an embedding that only
        #: wants the planner keeps working; a clarification turn is skipped rather
        #: than guessed at when it is absent.
        self.compiler = compiler
        self.device_id = device_id
        #: A device name -> validated target. Supplied by the API because only it
        #: holds the durable registry; a reasoner without one can still understand
        #: everything that does not name a computer.
        self.resolve = resolve
        #: The machine this control service serves, used to answer "which computer
        #: am I talking to?" when no device was selected.
        self.local_device_id = local_device_id
        #: How a specialist's question reaches a model, when one is configured. The
        #: caller supplies this already routed, so an arena call is subject to the
        #: same privacy rules, circuit breaker and budget as a planning call. Absent
        #: means the arena does not run: a specialist with no way to think is not
        #: worth the budget, and inventing findings would be worse.
        self.specialist_ask = specialist_ask
        #: The mission ledger, so an arena consultation cannot spend past the mission
        #: it belongs to.
        self.mission = mission
        #: How to reach a capability's definition, so a specialist proposal can be
        #: checked against its declared risk. Absent means only the registry's
        #: "does this exist" test applies, and the CRITICAL rule cannot fire — so the
        #: caller wires this from the same registry the planner uses.
        self.definition_for = definition_for
        #: The typed findings from the most recent consultation, empty when the
        #: last turn did not consult. A caller reads this to let an eligible
        #: proposal influence the plan; nothing here has any authority.
        self.last_findings: tuple[Any, ...] = ()

    # -- entry point -------------------------------------------------------

    def understand(self, text: str, conversation: Conversation) -> Understanding:
        request = " ".join(text.split())
        request = re.sub(r"^(?:hey\s+)?jarvis(?:[,!:]\s*|\s+|[.?]?$)", "", request, flags=re.I)
        if not request:
            return Understanding(kind="answer", reply="Say something first — or type it.")
        awaiting_product = conversation.awaiting_deal_product
        awaiting_repo = conversation.awaiting_github_repository
        conversation.awaiting_github_repository = False
        conversation.awaiting_deal_product = False
        if _CLEAR.match(request):
            return Understanding(
                kind="clear",
                reply="Conversation cleared. I have forgotten the references; nothing else changed.",
            )
        if _STATUS.match(request):
            return self._status(conversation)
        if _STOP.match(request):
            return self._stop(request, conversation)
        diagnosed = self._diagnose(request, conversation)
        if diagnosed is not None:
            return diagnosed
        switched = self._switch(request, conversation)
        if switched is not None:
            return switched
        if awaiting_repo and re.fullmatch(r"[\w-]+/[\w.-]+", request.rstrip(".?!")):
            return self._task(f"Show open issues in {request}", conversation)
        if awaiting_product:
            product = request.rstrip(".?!")
            command = re.match(
                r"^(?:open|launch|start|check|search|find|show|look|compare|buy|order|book|"
                r"send|tell|run|delete|close|play|pause|cancel|no|never mind)\b",
                product, re.I,
            )
            if not command and re.fullmatch(r"[\w][\w +.,&/()'-]{0,119}", product):
                return self._task(f"Find deals for {product}", conversation)
        # An outstanding question is answered before anything else: the user's reply
        # is far more likely to be "Calculator" than a fresh command, and treating it
        # as one would make them repeat the whole request.
        resumed = self._resume_goal(request, conversation)
        if resumed is not None:
            return resumed
        answer = self._task(request, conversation)
        conversation.awaiting_github_repository = answer.unresolved == ("github.repository",)
        conversation.awaiting_deal_product = (
            match_website_intent(request) == "deal.search" and answer.unresolved == ("web.query",)
        )
        return answer

    # -- device selection --------------------------------------------------

    def _switch(self, request: str, conversation: Conversation) -> Understanding | None:
        """Handle "switch to the Mac". ``None`` when the sentence is not a switch.

        The request does not change authority: it changes which computer later
        steps are *addressed to*, and the executor still resolves that address,
        checks its role and risk ceiling, and consults policy for the same actor.
        """
        match = _SWITCH.match(request)
        if match is None:
            return None
        named = (match.group("name") or match.group("bare") or "").strip(" .?!")
        if not named:
            return None
        if self.resolve is None:
            return Understanding(
                kind="answer",
                reply="I cannot look at the computer registry from here, so I will not guess which one you mean.",
            )
        choice = self.resolve(named)
        if not choice.resolved:
            return Understanding(
                kind="answer", reply=describe_choice(choice), unresolved=(choice.reason,)
            )
        state = "" if choice.online else " It is offline right now, so running anything there will be refused."
        return Understanding(
            kind="device",
            reply=f"Target computer is now {choice.name} ({choice.device_id}).{state}",
            target=choice,
            device_id=choice.device_id,
            device_name=choice.name,
        )

    # -- diagnosis ---------------------------------------------------------

    def _diagnose(self, request: str, conversation: Conversation) -> Understanding | None:
        """Decompose "check my backend and explain the latest error" into two reads.

        ``None`` when the sentence is not a diagnosis request. When it is, this builds
        a plan — never a diagnosis. Nothing here reads a log, guesses a process id or
        claims a cause: the first step is an ordinary registered status read, the
        second is an ordinary registered log read whose ``process_id`` is *bound* to
        what the first step observed. If nothing was observed, the second step is
        denied rather than run against an invented id.

        The explanation happens after that, in a separate explicit step the user can
        see (:mod:`actionmesh.voiceos.diagnosis_flow`), because an explanation is a
        claim and a claim needs evidence the system actually holds.
        """
        if _DIAGNOSE.search(request) is None:
            return None
        if not (
            self.known_action(_DIAGNOSE_STATUS_ACTION)
            and self.known_action(_DIAGNOSE_LOG_ACTION)
        ):
            # Saying "I could not map that" is better than proposing a plan one of
            # whose steps this build cannot serve: a plan that cannot run is a
            # promise, and this layer does not make promises about capabilities it
            # has not been told about.
            return Understanding(
                kind="answer",
                reply=(
                    "This control service does not register the reads that would let me "
                    "check a server and read its log, so I will not propose a plan I "
                    "cannot run. Nothing has happened."
                ),
            )
        name = _diagnose_name(request)
        status_step = TaskStep(
            index=0,
            label=(
                f"Check the status of {name}"
                if name
                else "Check which of this computer's servers are running"
            ),
            action_type=_DIAGNOSE_STATUS_ACTION,
            parameters={"name": name} if name else {},
        )
        log_step = TaskStep(
            index=1,
            label="Read the most recent output of that server",
            action_type=_DIAGNOSE_LOG_ACTION,
            bind={
                "process_id": {
                    "from_step": 0,
                    "key": "servers",
                    "field": "process_id",
                }
            },
        )
        # The explanation is a third step *described*, never dispatched: it has no
        # action type, so nothing in the pipeline could run it even by mistake. It is
        # placed in the plan so the user sees that an explanation is coming and that
        # it is separate from the reads — which is the whole product promise.
        analysis_step = TaskStep(
            index=2,
            label="Explain the latest error and suggest a fix",
            action_type="",
            # Read by the diagnose route and never persisted: the question this session
            # is answering, so the explanation is about what was asked.
            analysis={
                "question": request,
                "computer": self.device_id or conversation.device_id,
            },
        )
        session = self._session(request, [status_step, log_step, analysis_step], conversation)
        listing = "; ".join(f"{step.index + 1}) {step.label}" for step in session.steps)
        return Understanding(
            kind="task",
            reply=(
                f"Here is how I would find out: {listing}. "
                f"Target computer: {self._current_device(conversation)}. Nothing has run "
                "yet — press run and I will read the real status and the real log, then "
                "explain the latest error and suggest a fix. I will not change anything."
            ),
            session=session,
            device_id=session.device_id,
        )

    # -- conversational intents --------------------------------------------

    def _status(self, conversation: Conversation) -> Understanding:
        if not conversation.active_session_id:
            where = self._current_device(conversation)
            return Understanding(
                kind="answer",
                reply=f"No task is in progress on {where}. Ask for something and I will show a plan first.",
                device_id=conversation.device_id,
            )
        session = conversation.active_session
        if session is None:  # pragma: no cover - the caller always loads it
            return Understanding(kind="answer", reply="The active task could not be read.")
        return Understanding(kind="answer", reply=describe_session(session), session=session)

    def _current_device(self, conversation: Conversation) -> str:
        """How to name the target in a sentence: by device id, never by role."""
        if conversation.device_id:
            return f"computer {conversation.device_id!r}"
        if self.device_id:
            return f"computer {self.device_id!r}"
        if self.local_device_id is not None:
            local = self.local_device_id()
            if local:
                return f"the local computer {local!r}"
        return "whichever computer you have selected"

    def _stop(self, request: str, conversation: Conversation) -> Understanding:
        # "Stop the second one" names a *target* and becomes a proposed stop request that
        # goes through policy and approval like any other action. "Stop it" names the live
        # step of the active task and becomes a cancellation through ActionMesh. Both are
        # answers about a target; neither is an approval.
        step = self._reference_step(request, conversation)
        if step is not None:
            session = self._session(request, [step], conversation)
            target = next(iter(step.parameters.values()), "")
            return Understanding(
                kind="task",
                reply=(
                    f"I identified {target!r} on computer "
                    f"{self._current_device(conversation)}. Here is the stop "
                    "request — nothing has run yet."
                ),
                session=session,
                device_id=session.device_id,
            )
        if _REFERENCE_ORDINAL.search(request):
            return Understanding(
                kind="answer",
                reply=(
                    "I have no list to take that from. Ask me what is running first, then "
                    "say which one to stop."
                ),
            )
        active: TaskSession | None = conversation.active_session
        if active is None:
            return Understanding(
                kind="answer",
                reply="There is no running task for me to stop.",
            )
        running = next((item for item in active.steps if item.state == "running"), None)
        parked = next((item for item in active.steps if item.state == "awaiting_approval"), None)
        live = running or parked
        if live is None:
            return Understanding(
                kind="answer",
                reply=f"The task is {active.status}, so there is nothing running to stop.",
                session=active,
            )
        return Understanding(
            kind="stop",
            reply=f"Cancellation requested for {live.execution_id}. I will report what actually stopped.",
            target_execution_id=live.execution_id,
            session=active,
        )

    def _reference_step(self, request: str, conversation: Conversation) -> TaskStep | None:
        """Turn ``the second server`` into a step against the id the user was shown."""
        resolved = self._resolve_reference(request, conversation)
        if resolved is None:
            return None
        kind, value = resolved
        action_type, parameter = _STOP_ACTION.get(kind, ("", ""))
        if not action_type or not value:
            return None
        if not self.known_action(action_type):
            return None
        return TaskStep(
            index=0,
            label=f"{request.rstrip('.?!')} — {value}",
            action_type=action_type,
            parameters={parameter: value},
        )

    # -- task decomposition ------------------------------------------------

    def _mixed_workflow(self, request: str, conversation: Conversation) -> Understanding | None:
        """Combine independently supported commands into a single ordered task."""
        clauses = re.split(
            r"(?:,\s*|\s+)(?:and\s+)?then\s+(?=(?:open|launch|start|is|find|check|compare|search)\b)",
            request,
            flags=re.I,
        )
        if len(clauses) < 2 or not any(
            _browser_url(clause) or match_website_intent(clause) == "deal.search"
            for clause in clauses
        ):
            return None
        if len(clauses) > 8:
            return Understanding(kind="answer", reply="Use up to eight commands in one task.")
        supported = {MAC_APP_ACTION, MAC_APP_STATUS, "browser.open", "browser.search"}
        steps: list[TaskStep] = []
        for index, clause in enumerate(clauses, start=1):
            answer = self._task(clause, conversation)
            if answer.session is None:
                return Understanding(
                    kind="answer",
                    reply=f"Command {index} needs attention. {answer.reply}",
                    unresolved=answer.unresolved,
                )
            if answer.notes or any(step.action_type not in supported for step in answer.session.steps):
                return Understanding(
                    kind="answer",
                    reply=f"Command {index} cannot be included in this automatic task.",
                )
            for step in answer.session.steps:
                step.index = len(steps)
                steps.append(step)
        if len(steps) > 8:
            return Understanding(kind="answer", reply="This task needs more than eight steps. Split it into smaller tasks.")
        session = self._session(request, steps, conversation)
        return Understanding(
            kind="task", reply=f"I prepared {len(steps)} steps in order.", session=session,
            device_id=session.device_id,
        )

    def _connector_task(self, request: str, conversation: Conversation) -> Understanding | None:
        text = request.rstrip(".?!")
        repo = re.fullmatch(
            r"(?:find|search for|show) (?:a |the )?github repositor(?:y|ies) (?:named |for )?(.+?)"
            r"(?P<follow>,? (?:and )?then (?:show|list) (?:its )?open issues)?", text, re.I,
        )
        issues = re.fullmatch(r"(?:show|list|find) (?:the )?open issues (?:in|for|on) (.+)", text, re.I)
        drive = re.fullmatch(r"(?:find|search for|look for) (?:my )?(.+) in google drive", text, re.I)
        if repo:
            steps = [TaskStep(0, "Find GitHub repositories", GITHUB_REPOS, {"query": repo[1]})]
            if repo["follow"]:
                steps.append(TaskStep(
                    1, "Look up open issues in the verified repository", GITHUB_ISSUES, {},
                    when={"step": 0, "verified": True, "unique": True},
                    bind={"repository": {"from_step": 0, "key": "selected_repository"}},
                ))
        elif issues:
            target = issues[1].removesuffix(" on GitHub").strip()
            if not re.fullmatch(r"[\w-]+/[\w.-]+", target):
                return Understanding(
                    kind="answer", reply="Which GitHub repository? Give me its owner/name.",
                    unresolved=("github.repository",),
                )
            steps = [TaskStep(0, "Look up open GitHub issues", GITHUB_ISSUES, {"repository": target})]
        elif drive:
            steps = [TaskStep(0, "Search Google Drive by file name", DRIVE_SEARCH, {"query": drive[1]})]
        else:
            return None
        if any(not self.known_action(step.action_type) for step in steps):
            detail = (
                "Enable Google Drive read access and configure a read-only OAuth token."
                if drive else "Enable GitHub reads in Settings and restart the backend."
            )
            return Understanding(kind="answer", reply=detail)
        session = self._session(request, steps, conversation)
        return Understanding(kind="task", reply="I can check that source.", session=session,
                             device_id=session.device_id)

    def _ask_for_missing(
        self, request: str, conversation: Conversation
    ) -> Understanding | None:
        """Ask the one question that stands between the user and a plan.

        Returns ``None`` when the request is not a recognisable goal at all, so the
        caller keeps its own "I could not map that" answer. When it *is* recognisable
        but incomplete, the goal is stored on the conversation and the turn is an
        ``answer`` carrying the question -- nothing runs, and nothing is guessed.
        """
        if self.compiler is None:
            return None
        compiled = self.compiler.compile(request)
        if not compiled.missing:
            return None
        first = compiled.missing[0]
        conversation.pending_goal = {"intent": request, "field": first.field}
        remaining = len(compiled.missing) - 1
        follow = (
            f" ({remaining} more thing{'s' if remaining > 1 else ''} after that.)"
            if remaining
            else ""
        )
        return Understanding(
            kind="answer",
            reply=f"{first.question}{follow}",
            unresolved=(first.field,),
            notes=tuple(compiled.notes),
        )

    def _resume_goal(self, request: str, conversation: Conversation) -> Understanding | None:
        """Answer a question VoiceOS asked, without asking the user to repeat it.

        A goal that stopped for a missing fact is held on the conversation. This turn
        fills in *that* fact and recompiles the original intent; every other fact is
        already in the held goal. ``None`` when no question is outstanding, or when
        the answer is not usable -- in the second case the question is asked again
        rather than the answer being forced into a slot it does not fit.
        """
        pending = conversation.pending_goal
        if not pending or self.compiler is None:
            return None
        field_name = str(pending.get("field", ""))
        filled = {key: value for key, value in pending.items() if key.startswith("filled.")}
        answer = request.strip()
        # A sentence that is clearly a *new* command ends the old question rather
        # than being swallowed as an answer to it. The test is deliberately broad: a
        # reply beginning with a command verb is nearly always the user changing
        # direction, and forcing "clear" or "open calculator" into a recipient slot
        # produces a message to somebody called "clear".
        first_word = re.split(r"[\s,:.!?]+", answer.strip(), maxsplit=1)[0].lower()
        # "please open ..." is a command with a politeness prefix, not a name.
        stripped = re.sub(r"^(?:please|kindly|hey|ok|okay)[\s,]+", "", answer, flags=re.I)
        lead = re.split(r"[\s,:.!?]+", stripped.strip(), maxsplit=1)[0].lower()
        if (
            _CLEAR.match(answer)
            or _STOP.match(answer)
            or first_word in _COMMAND_VERBS
            or lead in _COMMAND_VERBS
            or len(answer.split()) > 12
        ):
            conversation.pending_goal = None
            # Fall through to normal handling rather than answering here: the new
            # command deserves its own interpretation, not a bare cancellation.
            return None
        if not answer:
            return None
        compiled = self.compiler.compile(str(pending.get("intent", "")))
        if not compiled.missing:
            conversation.pending_goal = None
            return None
        # The fact being answered has to be one this goal actually still needs. It is
        # *not* required to be first in a fresh compile of the original sentence: that
        # compile has no memory of the facts already given, so it would keep naming
        # the first one and a later question could never be answered.
        outstanding = {item.field for item in compiled.missing}
        if field_name not in outstanding:
            conversation.pending_goal = None
            return None
        target = field_name
        raw = answer.rstrip(" .?!")
        parameters = dict(filled)
        parameters[f"filled.{target}"] = raw
        session, still_missing = self._session_from_slots(
            str(pending.get("intent", "")), parameters, conversation
        )
        if still_missing:
            # The answer was usable but did not complete the goal. Ask the next
            # question and keep everything collected so far, so a multi-fact request
            # is a short exchange rather than a repeated command.
            nxt = still_missing[0]
            conversation.pending_goal = {
                "intent": str(pending.get("intent", "")),
                "field": nxt.field,
                **parameters,
            }
            return Understanding(
                kind="answer", reply=nxt.question, unresolved=(nxt.field,)
            )
        if session is None:
            conversation.pending_goal = {
                "intent": str(pending.get("intent", "")),
                "field": target,
                **parameters,
            }
            return Understanding(
                kind="answer",
                reply=f"I could not turn that into an action this service offers. "
                f"{compiled.missing[0].question}",
                unresolved=(target,),
            )
        conversation.pending_goal = None
        conversation.awaiting_github_repository = False
        conversation.awaiting_deal_product = False
        return Understanding(
            kind="task",
            reply=f"Understood — {raw}. I can do that now.",
            session=session,
            device_id=session.device_id,
            device_name=conversation.device_id,
        )

    def _session_from_slots(
        self, intent: str, slots: dict[str, str], conversation: Conversation
    ) -> tuple[TaskSession | None, tuple[Any, ...]]:
        """Rebuild a session from an intent plus the facts collected so far.

        Returns the session and whatever is *still* missing. The collected facts are
        applied to the actions the planner derives, so what runs is what the planner
        produced from a complete request rather than a hand-assembled action. A fact
        that leaves the goal incomplete is reported back so the caller can ask the
        next question instead of failing.
        """
        if self.compiler is None:
            return None, ()
        # Group the collected facts by the action they belong to.
        facts: dict[str, dict[str, str]] = {}
        for key, value in slots.items():
            if not key.startswith("filled."):
                continue
            # ``filled.<capability>.<parameter>``. A capability name can contain dots
            # ("message.send"), so split from the left on the marker and from the
            # right on the parameter -- never on the capability's own separators.
            rest = key[len("filled."):]
            action_type, _, name = rest.rpartition(".")
            if action_type and name:
                facts.setdefault(action_type, {})[name] = value

        # Ask the compiler which facts this kind of goal needs, so "what is still
        # missing" is answered from the *contract* rather than from a re-parse of the
        # original incomplete sentence -- which would report the fact just supplied
        # as missing again.
        contract = self.compiler.compile(intent)
        still_missing = tuple(
            item
            for item in contract.missing
            if item.field.rsplit(".", 1)[-1] not in facts.get(item.field.rsplit(".", 1)[0], {})
        )
        # Rebuild as soon as one capability has all of its facts; the planner parses
        # the sentence, so the conversation never assembles an action itself.
        sentences: list[str] = []
        for action_type, collected in facts.items():
            sentence = resume_intent(action_type, collected)
            if sentence:
                sentences.append(sentence)
        if not sentences:
            return None, still_missing or tuple(
                item for item in self.compiler.compile(intent).missing
            )
        resumed = self.compiler.compile(" then ".join(sentences))
        steps: list[TaskStep] = []
        for action in resumed.actions:
            parameters = dict(action.parameters)
            for name, value in facts.get(action.type, {}).items():
                parameters[name] = value
            if not self.known_action(action.type):
                continue
            steps.append(
                TaskStep(
                    index=len(steps),
                    label=f"Step {len(steps) + 1}: {action.type}",
                    action_type=action.type,
                    parameters=parameters,
                )
            )
        if not steps:
            return None, still_missing
        if still_missing:
            return None, still_missing
        if not steps:
            return None, ()
        return self._session(intent, steps, conversation, compiled=resumed), ()

    def _task(self, request: str, conversation: Conversation) -> Understanding:
        compare = re.match(r"compare workspace files\s+(.+)", request, re.I)
        if compare is not None:
            try:
                parts = shlex.split(compare[1])
            except ValueError:
                parts = []
            if len(parts) != 3 or parts[1].lower() != "and" or not parts[0] or not parts[2]:
                return Understanding(
                    kind="answer", reply='Say Compare workspace files "first path" and "second path".',
                )
            action = "device.files.compare"
            if not self.known_action(action):
                return Understanding(kind="answer", reply="Workspace file comparison is unavailable.")
            session = self._session(request, [
                TaskStep(index=0, label="Compare workspace files", action_type=action,
                         parameters={"left": parts[0], "right": parts[2]}),
            ], conversation)
            return Understanding(
                kind="task", reply="I can compare both files and report whether their bytes match.",
                session=session, device_id=session.device_id,
            )
        ensure = re.fullmatch(r"(?:ensure|make sure) (.+?) is running[.?!]?", request, re.I)
        if ensure is not None:
            name = ensure[1]
            app = name.lower()
            if app not in MAC_APPS:
                return Understanding(kind="answer", reply="Choose a supported Mac app.")
            if not all(self.known_action(action) for action in (MAC_APP_STATUS, MAC_APP_ACTION)):
                return Understanding(kind="answer", reply="Native app controls are unavailable here.")
            session = self._session(request, [
                TaskStep(index=0, label=f"Check {name}", action_type=MAC_APP_STATUS,
                         parameters={"app": app}),
                TaskStep(index=1, label=f"Open {name} only if closed", action_type=MAC_APP_ACTION,
                         parameters={"app": app}, when={"step": 0, "running": False}),
            ], conversation)
            return Understanding(
                kind="task",
                reply=f"I will check {name} and open it only if it is verified closed.",
                session=session,
                device_id=session.device_id,
            )
        if re.fullmatch(r"(?:open|launch|start) claude code[.?!]?", request, re.I):
            return Understanding(
                kind="answer",
                reply=(
                    "Claude Code terminal launch is unavailable here. Say Open Claude "
                    "to open the installed Claude desktop app."
                ),
            )
        connector = self._connector_task(request, conversation)
        if connector is not None:
            return connector
        mixed = self._mixed_workflow(request, conversation)
        if mixed is not None:
            return mixed
        url = _browser_url(request)
        if url is not None:
            if not self.known_action("browser.open"):
                return Understanding(
                    kind="answer",
                    reply="Enable the browser drive in Settings to open pages on this computer.",
                    unresolved=("browser capability not registered",),
                )
            session = self._session(request, [
                TaskStep(index=0, label="Open browser", action_type="browser.open", parameters={"url": url}),
            ], conversation)
            return Understanding(
                kind="task", reply="I can open that in the browser.", session=session,
                device_id=session.device_id,
            )
        step = self._reference_step(request, conversation)
        if step is not None:
            session = self._session(request, [step], conversation)
            target = next(iter(step.parameters.values()), "")
            return Understanding(
                kind="task",
                reply=(
                    f"I resolved that to {target!r} from what I showed you a moment ago. "
                    f"Plan: 1) {step.label}, on {self._current_device(conversation)}. "
                    "Nothing has run yet."
                ),
                session=session,
                device_id=session.device_id,
            )
        template = match_template(self.templates(), request)
        if template is not None:
            steps = [
                TaskStep(
                    index=index,
                    label=str(spec.get("label")),
                    action_type=str(spec.get("action")),
                    parameters=dict(spec.get("parameters") or {}),
                    when=dict(spec.get("when") or {}),
                )
                for index, spec in enumerate(template.steps)
            ]
            session = self._session(request, steps, conversation)
            listing = "; ".join(f"{step.index + 1}) {step.label}" for step in steps)
            return Understanding(
                kind="task",
                reply=(
                    f"Here is the plan from your configured task {template.name!r}: {listing}. "
                    f"Target computer: {self._current_device(conversation)}. Nothing has run yet."
                ),
                session=session,
                device_id=session.device_id,
            )
        website = self._website_step(request, conversation)
        if website is not None:
            return website
        plan = self.planner.plan(request)
        if plan.actions:
            steps = [
                TaskStep(
                    index=index,
                    label=(
                        f"Open {str(action.parameters.get('app', '')).title()}"
                        if action.type == MAC_APP_ACTION
                        else f"Check {str(action.parameters.get('app', '')).title()}"
                        if action.type == MAC_APP_STATUS else f"Run {action.type}"
                    ),
                    action_type=action.type,
                    parameters=dict(action.parameters),
                )
                for index, action in enumerate(plan.actions)
            ]
            # AgentArena, only where it earns its cost. A request that names a real
            # question — why something failed, whether it worked, what could go wrong —
            # gets specialist findings attached to the plan as *notes*; a launch or a
            # lookup takes the path above unchanged. The findings are text a person
            # reads, never steps: nothing a specialist says can become an action here.
            consultation = self._consult_arena(request, len(steps))
            if consultation is not None:
                specialist_notes = consultation
                plan = Plan(
                    intent=plan.intent,
                    actions=plan.actions,
                    notes=(*plan.notes, *specialist_notes),
                )
            session = self._session(
                request, steps, conversation,
                # A plan-derived session has a goal too: the compiler states what
                # success looks like for each capability it recognised. Without this
                # the common path — "just do the thing" — would have steps but no
                # stated goal, and GoalGuard would have nothing to check.
                compiled=(
                    self.compiler.compile(request) if self.compiler is not None else None
                ),
            )
            listing = "; ".join(f"{step.index + 1}) {step.label}" for step in steps)
            notes = tuple(plan.notes)
            return Understanding(
                kind="task",
                reply=(
                    f"Plan: {listing}. Target computer: {self._current_device(conversation)}. "
                    "Nothing has run yet."
                ),
                session=session,
                notes=notes,
                device_id=session.device_id,
            )
        missing = tuple(plan.notes) or ("no rule matched",)
        # The planner needs a complete request. Before reporting that the words were
        # not understood, ask whether this names a kind of goal whose details are
        # simply missing -- that is a question, and the goal is held so the answer can
        # be filled in without the user repeating themselves.
        asked = self._ask_for_missing(request, conversation)
        if asked is not None:
            return asked
        # A *drop* is different from no rule matching: the words were understood and
        # the action simply is not offered here. Saying "I could not map that" would
        # describe a parsing failure and hide the real one -- an operator who has not
        # enabled the laptop agent. Name the capability and the missing piece.
        # A privacy refusal is not a parsing failure. The request was understood and
        # policy declined to send it, so saying "I could not map that" would describe
        # the wrong problem and send the user looking for a missing capability.
        withheld = next(
            (note for note in plan.notes if "not sent:" in note), ""
        )
        if withheld:
            # The note is `the model did not answer this request (not sent: <reason>)`,
            # so the reason is everything after the marker, minus that closing paren.
            reason = withheld.split("not sent:", 1)[1].strip().rstrip(")").strip()
            return Understanding(
                kind="answer",
                reply=(
                    "I understood that, but I did not send it to the model: "
                    f"{reason}. The deterministic planner handled the rest of this "
                    "turn. Nothing has run."
                ),
                unresolved=missing,
            )
        dropped = sorted({
            note.split("'")[1]
            for note in plan.notes
            if note.startswith("dropped unregistered action type") and "'" in note
        })
        if dropped:
            return Understanding(
                kind="answer",
                reply=(
                    f"I understood that as asking for {', '.join(dropped)}, but this "
                    "control service does not offer it, so there is nothing to propose. "
                    "Enable the laptop agent (or the capability it needs) and ask again. "
                    "Nothing has run."
                ),
                unresolved=missing,
            )
        # Last resort, and the one place an investigation helps: nothing matched, so
        # the most useful answer is what a specialist can narrow about the request
        # itself. The findings are text with no steps — a finding is not a plan, and
        # nothing here may become one.
        investigated = self._consult_arena(request, len(plan.actions))
        if investigated is not None:
            # A proposal the registry knows and policy may permit can become a *real*
            # step here — a diagnostic the person reviews before pressing run. It is
            # not executed by this branch: it is a TaskStep like any other, so it goes
            # through the same policy, approval and verification as everything else.
            proposed = self._eligible_finding_step()
            if proposed is not None:
                session = self._session(request, [proposed], conversation,
                                        compiled=self.compiler.compile(request)
                                        if self.compiler is not None else None)
                return Understanding(
                    kind="task",
                    reply=(
                        "I could not map that directly, but an investigation suggested "
                        f"one check: {proposed.action_type}. Review it before running — "
                        "nothing has happened yet.\n"
                        + "\n".join(f"• {line}" for line in investigated)
                    ),
                    session=session,
                    notes=investigated,
                    device_id=session.device_id,
                )
            return Understanding(
                kind="answer",
                reply=(
                    "I could not map that to an action this control service registers, "
                    "so nothing was run. Here is what an investigation found:\n"
                    + "\n".join(f"• {line}" for line in investigated)
                ),
                notes=investigated,
                unresolved=missing,
            )
        return Understanding(
            kind="answer",
            reply=(
                "I could not safely map that to an action this control service registers. "
                "Ask me what is running, name the target, or add a task template for it."
            ),
            unresolved=missing,
        )

    def _website_step(self, request: str, conversation: Conversation) -> Understanding | None:
        """A website workflow matched by NL intent, or ``None`` to fall through.

        This branch runs *before* the generic planner. It only fires when the
        capability's every action is registered here (``known_action``), so a
        machine with the browser agent disabled gets the honest refusal below
        rather than a plan it cannot run. When a required field is missing, the
        answer is the field's prompt and there is no session — nothing is
        proposed until the user supplied the detail.
        """
        name = match_website_intent(request)
        if name is None:
            return None
        template = resolve_template(name)
        fields = extract_website_fields(request, name)
        missing_field = clarification_field(template, fields)
        if name == "deal.search" and missing_field is not None:
            return Understanding(
                kind="answer",
                reply=clarification_prompt(template, missing_field),
                unresolved=(missing_field,),
            )
        if not all(self.known_action(str(step.get("action"))) for step in template.steps):
            return Understanding(
                kind="answer",
                reply=(
                    f"I understood that as asking for the {name} website workflow, but "
                    "this control service does not offer the browser capabilities it "
                    "needs. Enable the laptop agent and browser drive in Settings "
                    "and ask again. Nothing has run."
                ),
                unresolved=("browser capability not registered",),
            )
        if missing_field is not None:
            return Understanding(
                kind="answer",
                reply=f"{clarification_prompt(template, missing_field)} Nothing has run yet.",
                unresolved=(missing_field,),
            )
        steps = [
            TaskStep(
                index=index,
                label=str(spec.get("label")),
                action_type=str(spec.get("action")),
                parameters={
                    key: substitute(value, fields) if isinstance(value, str) else value
                    for key, value in dict(spec.get("parameters") or {}).items()
                },
                when=dict(spec.get("when") or {}),
                bind=dict(spec.get("bind") or {}),
            )
            for index, spec in enumerate(template.steps)
        ]
        # Selection → submit binding (parity with build_workflow): a user-selected
        # ref must reach the submit step's declared param without executing it.
        _SELECTION_TO_SUBMIT: dict[str, dict[str, str]] = {
            BOOKING_SUBMIT_ACTION: {"journey": "selected.train_ref"},
            ORDER_PLACE_ACTION: {"items": "selected.restaurant_ref"},
        }
        for step in steps:
            mapping = _SELECTION_TO_SUBMIT.get(step.action_type)
            if not mapping:
                continue
            for target, source_field in mapping.items():
                selected = fields.get(source_field)
                if selected not in (None, ""):
                    step.parameters[target] = str(selected)
        session = self._session(request, steps, conversation)
        listing = "; ".join(f"{step.index + 1}) {step.label}" for step in steps)
        submit_note = (
            " The final step submits and will park for your approval before anything is booked."
            if template.submit_action is not None
            else " This is read-only — nothing will be booked or ordered."
        )
        if name == "deal.search":
            submit_note = (
                " I will open search results for comparison."
                " Prices, sellers, and checkout need separate verification."
            )
        return Understanding(
            kind="task",
            reply=(
                f"Here is the plan for {template.name}: {listing}.{submit_note} "
                f"Target computer: {self._current_device(conversation)}. Nothing has run yet."
            ),
            session=session,
            device_id=session.device_id,
        )

    def _session(
        self,
        request: str,
        steps: list[TaskStep],
        conversation: Conversation,
        *,
        compiled: Any = None,
    ) -> TaskSession:
        target = self.device_id or conversation.device_id
        for step in steps:
            # A step built from a reference inherits the target at *run* time (it
            # keeps ``""``), so a later "switch to the Mac" applies to it. A step
            # that already names its computer keeps it: a multi-device plan must
            # not be rewritten by a switch that came after it was proposed.
            if not step.device_id:
                step.device_id = target
        session = TaskSession(
            session_id=f"task_{uuid.uuid4().hex[:12]}",
            actor_id=conversation.actor_id,
            request=request,
            device_id=target,
            steps=steps,
            goal=_bind_goal(compiled, request, target),
        )
        conversation.active_session_id = session.session_id
        return session

    def _consult_arena(self, request: str, steps: int) -> tuple[str, ...] | None:
        """Ask the specialists about a request that warrants them, or ``None``.

        Returns the findings as plan *notes* — text a person reads. They are never
        turned into steps: a specialist's output is untrusted, and the one thing it
        must not be able to do is become an action. The plan that runs is the planner's,
        unchanged.

        Returns ``None`` when the request is simple (the common case), when no model is
        wired, or when the arena produced nothing worth quoting. A consultation that
        failed is reported as a note saying so rather than silently — a user who asked
        "why did it fail" deserves to know the investigation did not happen, instead of
        believing the plan's silence meant there was nothing to find.
        """
        from actionmesh.voiceos.arena_supervisor import (
            ArenaRun,
            SpecialistRun,
            run_arena,
            select,
        )
        from actionmesh.voiceos.mission_class import classify_mission
        from actionmesh.voiceos.specialists import model_specialist

        mission_class = classify_mission(request, steps=steps)
        if mission_class.simple:
            return None
        if self.specialist_ask is None:
            # Nothing to think with. Saying so is better than a silent "no findings",
            # which would read as "the investigation found nothing".
            return (
                "I could not investigate this: no model is configured to consult.",
            )
        chosen = select(mission_class.situations)
        arena = ArenaRun(mission=request[:120], needs=mission_class.situations)
        for spec in chosen:
            arena.runs.append(SpecialistRun(role=spec.role))
        findings: list[Any] = []

        def implementation(role: Any) -> Any:
            """Ask the model, and keep the structured findings as well as the claims."""
            from actionmesh.voiceos.specialists import SYSTEM_PROMPTS, findings_from

            def run(text: str) -> Any:
                answer = self.specialist_ask(SYSTEM_PROMPTS[role], text) if self.specialist_ask else None
                if answer:
                    try:
                        parsed = json.loads(answer[answer.find("{"): answer.rfind("}") + 1])
                    except (ValueError, TypeError):
                        parsed = None
                    built = findings_from(role, parsed) if parsed is not None else ()
                    findings.extend(built)
                    if built:
                        # The claim list mirrors the findings so arbitration and the
                        # notes below see the same content.
                        return tuple(
                            Claim(role=role, statement=item.claim, evidence=item.evidence)
                            for item in built
                        )
                return model_specialist(role, lambda system, user: answer)(text)

            return run

        implementations = {spec.role: implementation(spec.role) for spec in chosen}
        run_arena(arena, request=request, specialists=implementations, budget=self.mission)
        # Remember what the specialists concluded, so the caller can let an eligible
        # proposal influence the plan. Held on the instance for this call only.
        self.last_findings = tuple(findings)
        lines: list[str] = []
        for item in arena.runs:
            if item.state.value == "failed":
                lines.append(f"{item.role.value} could not run: {item.error}")
                continue
            for claim in item.claims:
                lines.append(f"{item.role.value}: {claim.statement}")
        if not lines:
            return None
        # A conflict is the most useful thing the arena can report, so it leads.
        conflicts = [res for res in arena.resolutions if res.verdict.value == "conflicting"]
        header = (
            f"Consulted {len(arena.runs)} specialist(s)."
            if not conflicts
            else f"Consulted {len(arena.runs)} specialist(s); {len(conflicts)} finding(s) "
            "were contested — see below."
        )
        return (header, *lines[:6])

    def _eligible_finding_step(self) -> TaskStep | None:
        """A real step from a specialist's proposed *diagnostic*, if it is eligible.

        Only a ``diagnostic`` proposal is considered, never a ``repair``: a check the
        user reviews is a reasonable thing for an investigation to suggest, while
        offering to fix the problem as the first step would put a side effect in front
        of someone who asked a question.

        Eligibility is the registry's and the risk model's decision, not the finding's
        confidence. A proposed capability this deployment does not register, or one
        declared CRITICAL, is refused — and the refusal is a note, so the user sees
        that something was suggested and why it was not offered.
        """
        from actionmesh.voiceos.findings import eligible_proposal

        for finding in reversed(getattr(self, "last_findings", ())):
            if finding.diagnostic is None:
                continue
            verdict = eligible_proposal(
                finding.diagnostic,
                known=self.known_action,
                definition_for=getattr(self, "definition_for", None),
            )
            if not verdict.eligible:
                continue
            return TaskStep(
                index=0,
                label=f"Check {verdict.action_type}",
                action_type=verdict.action_type,
                parameters=dict(finding.diagnostic.parameters),
            )
        return None

    def _resolve_reference(
        self, request: str, conversation: Conversation
    ) -> tuple[str, str] | None:
        """``the second server`` -> the id the user was actually shown."""
        match = _REFERENCE_ORDINAL.search(request)
        if not match:
            return None
        kind = match.group(1).lower()
        ordinal_token = match.group(0).lower()
        number = None
        for word, value in _ORDINAL_WORDS.items():
            if word in ordinal_token:
                number = value
                break
        if number is None:
            digits = re.search(r"(\d+)", ordinal_token)
            number = int(digits.group(1)) if digits else None
        if number is None:
            return None
        pool = [
            item
            for item in conversation.references
            if kind in {"one", item.get("kind", "")}
        ]
        if not pool:
            return None
        index = len(pool) - 1 if number == -1 else number - 1
        if not 0 <= index < len(pool):
            return None
        chosen = pool[index]
        return (kind if kind != "one" else chosen.get("kind", "one"), chosen.get("id", ""))


def _bind_goal(compiled: Any, request: str, device_id: str) -> GoalBinding | None:
    """The goal a session is for, when one was compiled.

    ``compiled`` is a :class:`~actionmesh.core.intent_compiler.CompiledGoal` or ``None``.
    A session built by a template, a reference or a raw plan has no compiled goal, and
    binding an invented one would make "did the goal succeed" answerable about
    something the user never asked for. ``None`` says that plainly.

    Constraints are carried as the strings the compiler recorded. They are *not*
    interpreted into policy here — the compiler says as much — so they are held for
    the verifier and for display, never treated as a permission or a prohibition the
    engine enforces.
    """
    if compiled is None:
        return None
    state = getattr(compiled, "state", None)
    return GoalBinding(
        intent=str(getattr(compiled, "intent", "") or request),
        state=str(getattr(state, "value", state) or ""),
        success=tuple(
            condition.as_dict() for condition in getattr(compiled, "success", ())
        ),
        constraints=tuple(
            note.split(":", 1)[1].strip()
            for note in getattr(compiled, "notes", ())
            if note.startswith("constraints were recorded but not interpreted:")
        ),
        device_id=device_id,
    )


def describe_session(session: TaskSession) -> str:
    """A sentence about where a task actually stands. No optimism, no padding."""
    done = [step for step in session.steps if step.settled]
    # The analysis step is not a step the orchestrator runs; it is filled by the diagnose
    # route. Counting it as outstanding would report a finished read as unfinished.
    work = [step for step in session.steps if not step.analysis]
    current: TaskStep | None = session.pending_step()
    parts = [
        f"Task {session.session_id}: {len(done)} of {len(work)} steps settled, status {session.status}."
    ]
    if session.device_id:
        # Always before the step list: a reader has to be able to see *which
        # computer* a task is about before reading what it did there.
        parts.append(f"Target computer: {session.device_id}.")
    for step in session.steps:
        evidence = ""
        if step.verified is True:
            evidence = " · verified"
        elif step.verified is False:
            evidence = " · NOT verified"
        elsewhere = (
            f" · on {step.device_id}"
            if step.device_id and step.device_id != session.device_id
            else ""
        )
        if step.analysis:
            answered = bool(str(step.analysis.get("result") or ""))
            state = "explained" if answered else "awaiting your request"
            parts.append(f"  {step.index + 1}) {step.label} — {state} (this is not run)")
            continue
        parts.append(
            f"  {step.index + 1}) {step.label} — {step.state}{evidence}{elsewhere}"
        )
    if current is not None:
        parts.append(f"Next: {current.label} ({current.state}).")
    if session.summary:
        parts.append(session.summary)
    return "\n".join(parts)


def observed_references(action_type: str, result: dict[str, Any]) -> list[dict[str, str]]:
    """Remember what an observation listed, so a later turn can point at it.

    Reads the provider's own result shape (``processes``, ``servers``, ``projects``,
    ``entries``) — the unprojected data the server holds. The client only ever sees
    counts and short rows, so a reference here is to something the user was *shown*,
    which is the only kind of reference that is fair to resolve.
    """
    out: list[dict[str, str]] = []
    kind_by_key = {
        "processes": "process",
        "servers": "server",
        "projects": "project",
        "editors": "editor",
        "entries": "file",
    }
    for key, kind in kind_by_key.items():
        rows = result.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            identifier = str(
                row.get("process_id") or row.get("name") or row.get("project") or row.get("path") or ""
            ).strip()
            if not identifier:
                continue
            label = str(row.get("label") or row.get("command") or identifier).strip()
            out.append({"kind": kind, "id": identifier, "label": label, "action_type": action_type})
    return out


__all__ = ["Reasoner", "Understanding", "describe_session", "observed_references"]
