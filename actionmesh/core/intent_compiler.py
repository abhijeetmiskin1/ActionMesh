"""IntentCompiler — turn a sentence into a typed, checkable goal.

The planner already turns text into candidate actions. What it does not do is say
*what success looks like*, *what is missing*, or *when to stop*. Without those, a
planner's output is a list of steps with no way to tell whether the job was done,
and a request that silently omitted half its inputs still looks complete.

This module adds that layer. Three constraints keep it from becoming a second
planner or a second authority:

* it **delegates** action selection to the existing planner, so there is one rule
  table and one notion of what can be proposed;
* a compiled goal is **data**, exactly like a proposal — it may name capabilities
  and conditions, but it cannot carry a grant, a risk overrides or an approval;
* an unresolved goal is returned as unresolved. Guessing a missing recipient would
  turn "I could not understand" into "I did something you did not ask for".
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from actionmesh.core.planner import Plan, Planner, ProposedAction


class GoalState(StrEnum):
    """How complete a compiled goal is.

    ``NEEDS_CLARIFICATION`` is a first-class outcome, not an error: a user asked for
    something the system can name but cannot yet attempt, and the honest response is
    to say which fact is missing.
    """

    READY = "ready"
    NEEDS_CLARIFICATION = "needs_clarification"
    UNPLANNED = "unplanned"

@dataclass(frozen=True)
class SuccessCondition:
    """What has to be true for the goal to count as met.

    Kept as a typed statement rather than prose so it can be checked by the
    verification layer later. ``kind`` is an observation the system already knows how
    to make; anything else is refused rather than stored as an unverifiable wish.
    """

    kind: str
    description: str
    #: The action whose effect this condition observes. Empty means "any".
    action_type: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "description": self.description,
            "action_type": self.action_type,
        }

#: Conditions this build can actually evaluate. A goal whose success cannot be
#: observed would be exactly the "mark it recovered because the command returned"
#: failure the platform forbids, so unknown kinds are not accepted.
KNOWN_CONDITIONS: frozenset[str] = frozenset(
    {"action_succeeded", "file_exists", "process_running", "app_running"}
)

@dataclass(frozen=True)
class MissingInformation:
    """One fact the request needs and does not contain."""

    field: str
    question: str

    def as_dict(self) -> dict[str, Any]:
        return {"field": self.field, "question": self.question}

@dataclass(frozen=True)
class Budget:
    """How much work a goal may spend before it stops.

    ``max_actions`` is enforced while compiling. ``max_seconds`` is carried for the
    caller because only the executor knows wall-clock time; compiling a goal does not
    run anything.
    """

    max_actions: int = 8
    max_seconds: float = 300.0

    def as_dict(self) -> dict[str, Any]:
        return {"max_actions": self.max_actions, "max_seconds": self.max_seconds}

@dataclass(frozen=True)
class CompiledGoal:
    """A typed goal: what to do, how success is recognised, and what is missing.

    This is untrusted data with the same standing as a plan. It is returned to a
    caller to show, confirm or reject; it authorizes nothing.
    """

    intent: str
    state: GoalState
    actions: tuple[ProposedAction, ...] = ()
    success: tuple[SuccessCondition, ...] = ()
    missing: tuple[MissingInformation, ...] = ()
    notes: tuple[str, ...] = ()
    budget: Budget = field(default_factory=Budget)

    @property
    def ready(self) -> bool:
        return self.state is GoalState.READY

    def as_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "state": self.state.value,
            "actions": [action.as_dict() for action in self.actions],
            "success": [condition.as_dict() for condition in self.success],
            "missing": [item.as_dict() for item in self.missing],
            "notes": list(self.notes),
            "budget": self.budget.as_dict(),
        }

#: Recognises *what kind of thing* a request is about, without inventing its details.
#: The planner needs a complete request ("tell alice: hi"); a user who says "send a
#: message" has expressed a clear goal and omitted one fact, and the useful answer is
#: "who to?" rather than "I did not understand". Each pattern maps to a capability
#: whose :data:`REQUIRED_FACTS` then drive the questions. Patterns are deliberately
#: narrow: a shape that matches too much would turn unrelated text into a confident
#: question about the wrong thing.
INTENT_SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "message.send",
        re.compile(
            r"^(?:please\s+)?(?:send|write|compose)\s+(?:a|an|the)?\s*(?:message|text|note)"
            r"(?:\s+to\s+(?:someone|somebody|anyone))?\s*$",
            re.I,
        ),
    ),
    (
        "reminder.create",
        re.compile(r"^(?:please\s+)?(?:set\s+)?(?:a\s+)?reminder\s*$", re.I),
    ),
    (
        "calendar.create",
        re.compile(
            r"^(?:please\s+)?(?:schedule|create|book)\s+(?:a|an|the)?\s*"
            r"(?:event|meeting|appointment)\s*$",
            re.I,
        ),
    ),
    (
        "search.web",
        re.compile(
            r"^(?:please\s+)?(?:search|look\s+up|google)\s+(?:the\s+web\s+)?(?:for\s+)?$",
            re.I,
        ),
    ),
    (
        # The native launcher is the registered capability; ``system.launch_app``
        # appears in the planner's older rule table but is not in the registry, so
        # naming it here would ask a question about a capability that cannot run.
        "device.app.launch_native",
        re.compile(r"^(?:please\s+)?open\s+(?:an?\s+|the\s+)?(?:app|application)\s*$", re.I),
    ),
    (
        # The mock/desktop launcher, present only on a control plane without a real
        # agent. Recognising it keeps "open an app" a question rather than a shrug on
        # such a deployment; a registry that lacks it drops it through known_action.
        "system.launch_app",
        re.compile(r"^(?:please\s+)?open\s+(?:an?\s+|the\s+)?(?:app|application)\s*$", re.I),
    ),
    (
        "device.files.read",
        re.compile(r"^(?:please\s+)?(?:read|show|open)\s+(?:a\s+|the\s+)?file\s*$", re.I),
    ),
)

#: Words that stand in for a value the user did not give. The planner's patterns are
#: built to extract a parameter from "schedule a meeting", which makes them treat
#: "a meeting" as the event title -- true to the grammar, wrong about the intent. A
#: placeholder must become a question, never a parameter.
PLACEHOLDER_VALUES: frozenset[str] = frozenset(
    {
        "a", "an", "the", "some", "something", "anything", "it", "this", "that",
        "a message", "a text", "a note", "a reminder", "a meeting", "an event",
        "an appointment", "an app", "an application", "the app", "a file", "the file",
        "something else",
    }
)

def _is_placeholder(value: object) -> bool:
    return str(value or "").strip().lower() in PLACEHOLDER_VALUES

#: How to rebuild a complete request once its facts are known. The planner parses
#: *sentences*, so a value handed back as "mom" has to become the sentence the user
#: would have said if they had given everything at once. Building the sentence and
#: re-planning keeps one parser: the conversation never assembles an action itself.
RESUME_TEMPLATES: dict[str, tuple[tuple[str, ...], str]] = {
    # (fact order, template). ``{name}`` is replaced by the collected value.
    "message.send": (("to", "message"), "tell {to}: {message}"),
    "reminder.create": (("text",), "remind me to {text}"),
    "calendar.create": (("title",), "schedule {title}"),
    "search.web": (("query",), "search for {query}"),
    "device.app.launch_native": (("app",), "open {app}"),
    "device.app.open": (("app",), "open {app}"),
    "system.launch_app": (("app",), "open {app}"),
    "device.files.read": (("path",), "read file {path}"),
    "file.read": (("path",), "read file {path}"),
}

def resume_intent(action_type: str, facts: dict[str, str]) -> str | None:
    """The sentence a user would have said, given the facts they have now supplied.

    Returns ``None`` when a fact is still missing or the capability has no template,
    which the caller treats as "ask another question" rather than "build it by hand".
    """
    spec = RESUME_TEMPLATES.get(action_type)
    if spec is None:
        return None
    order, template = spec
    values = {name: str(facts.get(name, "")).strip() for name in order}
    if any(not value for value in values.values()):
        return None
    return template.format(**values)

#: What each capability needs before it can run, expressed as the parameter that
#: carries it and the question to ask when it is absent. Keys are capability names as
#: the planner emits them; a capability absent from this table is assumed to need
#: nothing beyond what its schema requires, which the validator enforces.
REQUIRED_FACTS: dict[str, tuple[tuple[str, str], ...]] = {
    # A message needs both halves. Listing only the recipient would let "send a
    # message" + one answer look complete, and the body would then be whatever the
    # resume template could not supply.
    "message.send": (
        ("to", "Who should the message go to?"),
        ("message", "What should the message say?"),
    ),
    "reminder.create": (("text", "What should the reminder say?"),),
    "calendar.create": (("title", "What should the event be called?"),),
    "search.web": (("query", "What should I search for?"),),
    "device.files.read": (("path", "Which file should I read?"),),
    "device.files.write": (("path", "Which file should I write?"),),
    "device.app.launch_native": (("app", "Which application should I open?"),),
    "device.app.open": (("app", "Which application should I open?"),),
}

#: How success is recognised for each capability, when it can be. A capability that#: is not listed still gets an ``action_succeeded`` condition, which is weaker than a
#: real observation and is labelled as such rather than presented as proof the
#: user's intent was met.
SUCCESS_FOR: dict[str, SuccessCondition] = {
    "device.app.launch_native": SuccessCondition(
        "app_running", "the application is running afterwards", "device.app.launch_native"
    ),
    "device.app.open": SuccessCondition(
        "app_running", "the application is running afterwards", "device.app.open"
    ),
    "device.files.write": SuccessCondition(
        "file_exists", "the file exists afterwards", "device.files.write"
    ),
    "device.process.start": SuccessCondition(
        "process_running", "the managed process is alive afterwards", "device.process.start"
    ),
}

class IntentCompiler:
    """Compile an intent into a typed goal using the existing planner.

    The planner is injected rather than constructed so the compiler cannot become a
    second rule table by accident: there is exactly one planner in a process and this
    class only annotates its output.
    """

    def __init__(
        self,
        planner: Planner,
        *,
        max_actions: int = 8,
        available: Callable[[str], bool] | None = None,
    ) -> None:
        if max_actions < 1:
            raise ValueError("max_actions must be at least 1")
        self.planner = planner
        self.max_actions = max_actions
        #: Which capability names this deployment registers. Recognition uses it to
        #: name the form that can actually run: `open an app` is served by
        #: ``device.app.launch_native`` on an agent, ``system.launch_app`` on a bare
        #: control plane. Without it the compiler would ask about whichever came
        #: first in the table.
        self.available = available

    def _recognise(self, intent: str) -> str | None:
        """The capability this request is clearly *about*, or ``None``.

        Returns a capability name only -- never parameters. The point is to ask the
        user a useful question, so inventing the missing facts here would defeat it.
        When several shapes match, the first one this deployment actually registers
        wins; if none is registered, the first match is still returned so the caller
        can say what was understood rather than claiming it was not.
        """
        text = " ".join(intent.split())
        matches = [name for name, pattern in INTENT_SHAPES if pattern.match(text)]
        if not matches:
            return None
        if self.available is not None:
            for name in matches:
                if self.available(name):
                    return name
        return matches[0]

    def compile(self, intent: str, *, constraints: tuple[str, ...] = ()) -> CompiledGoal:
        """Turn ``intent`` into a goal, or say precisely why it cannot be one.

        ``constraints`` are user-stated limits ("do not send anything"). They are
        carried through as notes and, at present, are *not* interpreted into policy —
        saying that they were would be a claim this layer cannot back. They are
        surfaced so a caller and a user can see they were heard.
        """
        if not isinstance(intent, str) or not intent.strip():
            return CompiledGoal(
                intent="",
                state=GoalState.UNPLANNED,
                missing=(MissingInformation("intent", "What would you like me to do?"),),
                notes=("intent was empty",),
            )
        plan: Plan = self.planner.plan(intent)
        if plan.empty:
            # The planner only matches a complete request. Before reporting that the
            # request was not understood, ask whether it names a *kind* of goal whose
            # details are simply not here yet -- that is a question to ask, not a
            # failure to hide behind "no rule matched".
            recognised = self._recognise(intent)
            if recognised is not None:
                questions = tuple(
                    MissingInformation(f"{recognised}.{name}", question)
                    for name, question in REQUIRED_FACTS.get(recognised, ())
                )
                return CompiledGoal(
                    intent=" ".join(intent.split()),
                    state=GoalState.NEEDS_CLARIFICATION,
                    missing=questions,
                    notes=(f"recognised a request for {recognised}; its details are missing",),
                    budget=Budget(max_actions=self.max_actions),
                )
            return CompiledGoal(
                intent=plan.intent,
                state=GoalState.UNPLANNED,
                notes=tuple(plan.notes) or ("no action matched this request",),
            )

        notes = list(plan.notes)
        if constraints:
            notes.append(
                "constraints were recorded but not interpreted: " + "; ".join(constraints)
            )

        selected = plan.actions[: self.max_actions]
        if len(plan.actions) > len(selected):
            notes.append(
                f"stopped at {self.max_actions} actions; "
                f"{len(plan.actions) - len(selected)} step(s) left out"
            )

        # A placeholder is not a value. Drop it from the proposal as well as reporting
        # it, so a caller that ignores `missing` still cannot run "create an event
        # called 'a meeting'".
        cleaned: list[ProposedAction] = []
        for action in selected:
            kept = {
                key: value
                for key, value in action.parameters.items()
                if not _is_placeholder(value)
            }
            if kept != dict(action.parameters):
                dropped = sorted(set(action.parameters) - set(kept))
                notes.append(
                    f"{action.type}: treated {', '.join(dropped)} as unfilled rather than a value"
                )
            cleaned.append(ProposedAction(action.type, kept))
        selected = tuple(cleaned)

        missing: list[MissingInformation] = []
        seen: set[str] = set()
        for action in selected:
            for name, question in REQUIRED_FACTS.get(action.type, ()):
                if name in seen:
                    continue
                value = action.parameters.get(name, "")
                if not str(value).strip() or _is_placeholder(value):
                    missing.append(MissingInformation(f"{action.type}.{name}", question))
                    seen.add(name)
        success = tuple(
            SUCCESS_FOR.get(
                action.type,
                SuccessCondition(
                    "action_succeeded",
                    f"{action.type} reported success",
                    action.type,
                ),
            )
            for action in selected
        )
        for condition in success:
            if condition.kind not in KNOWN_CONDITIONS:
                notes.append(f"dropped unverifiable success condition {condition.kind!r}")
        success = tuple(c for c in success if c.kind in KNOWN_CONDITIONS)

        state = GoalState.NEEDS_CLARIFICATION if missing else GoalState.READY
        return CompiledGoal(
            intent=plan.intent,
            state=state,
            actions=tuple(selected),
            success=success,
            missing=tuple(missing),
            notes=tuple(notes),
            budget=Budget(max_actions=self.max_actions),
        )

__all__ = [
    "KNOWN_CONDITIONS",
    "REQUIRED_FACTS",
    "SUCCESS_FOR",
    "Budget",
    "CompiledGoal",
    "GoalState",
    "IntentCompiler",
    "MissingInformation",
    "SuccessCondition",
]
