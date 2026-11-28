"""Mission classification — is this request simple, or does it need a panel?

The arena exists to answer questions a single lookup cannot: what is actually wrong,
what does the evidence say, what would break. Most requests are not those questions.
"Open Calculator" is one action with a known answer, and running three specialists on
it would burn budget to reach the same conclusion more slowly.

So this module decides, from the request and the plan, which situations apply. It is
deliberately conservative in the direction of *less* work: an unrecognised request
gets ``planning``, which activates the planner alone. A wrong "complex" is a slow,
expensive answer to a question nobody found hard; a task that genuinely needed a panel
and did not get one is visible as an unmet goal, which the user can escalate.

What it will not do: infer complexity from length, or from "this sounds important".
Longer sentences are not harder problems, and a classifier tuned on adjectives would
activate specialists for politeness. It looks for *structural* signals — a request that
asks why something happened, or asks for a comparison, or names a failure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: Structural signals, each mapped to the situations it justifies. Ordered: the first
#: match on a signal contributes, and several can apply. Patterns are narrow on
#: purpose — "open" does not appear, because every simple request opens something.
_SIGNALS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    # "Why did the build fail", "what is wrong with the service", "diagnose".
    (
        re.compile(
            r"\b(?:why|diagnose|what(?:'s| is) (?:wrong|broken|failing)|"
            r"figure out (?:why|what)|root cause|troubleshoot)\b",
            re.I,
        ),
        ("diagnosis",),
    ),
    # A named failure the user already observed.
    (
        re.compile(
            r"\b(?:crash(?:ed|ing)?|fail(?:ed|ing|s)?|"
            r"(?:not|isn'?t) (?:running|responding|working|starting)|"
            r"(?:down|unreachable|offline)|error(?:s|ing)?)\b",
            re.I,
        ),
        ("diagnosis",),
    ),
    # Comparing options is a real reasoning task, not a lookup.
    (
        re.compile(r"\b(?:compare|weigh|trade-?offs?|pros and cons|versus|vs\.?)\b", re.I),
        ("arbitration",),
    ),
    # Requests that ask for an assessment rather than a fact.
    (
        re.compile(
            r"\b(?:review|audit|assess|evaluate|analyz[es]|investigate|examine)\b",
            re.I,
        ),
        ("discovery", "verification"),
    ),
    # An explicit ask for corroboration or a second opinion.
    (
        re.compile(r"\b(?:double[- ]check|confirm|make sure (?:it|that)|verify|validate)\b", re.I),
        ("verification",),
    ),
    # Anything the user flags as consequential before it runs.
    (
        re.compile(
            r"\b(?:before (?:you|we) (?:do|run|apply|delete)|"
            r"(?:careful|risky|dangerous|irreversible|permanent)|"
            r"(?:do not|don'?t) (?:lose|break))\b",
            re.I,
        ),
        ("risk",),
    ),
)

#: Requests that are a single lookup or a single side effect. These short-circuit the
#: analysis entirely: even if the text happens to contain "check", "show me the
#: calculator status" is one capability, not an investigation. Kept as whole-phrase
#: matches so it cannot swallow a longer request that merely starts this way.
_SIMPLE = re.compile(
    r"^(?:please\s+)?(?:open|launch|start|close|quit|stop)\s+(?:the\s+)?"
    r"(?:app(?:lication)?\s+)?[\w .+-]{1,40}$",
    re.I,
)

#: The hard ceiling on situations one mission may activate. Nine roles are available;
#: a request that matched six signals is usually a request to do several things, and
#: splitting it is the user's call rather than a fan-out this module decides.
MAX_SITUATIONS = 3


@dataclass(frozen=True)
class MissionClass:
    """What kind of attention a request needs, and why.

    ``simple`` is the load-bearing field: when true the caller must take the existing
    lightweight path unchanged. ``situations`` names what a panel would be asked to
    examine, and ``reason`` says which signals fired so a user can see why a mission
    got help they did not obviously ask for.
    """

    simple: bool
    situations: tuple[str, ...] = ()
    reason: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "simple": self.simple,
            "situations": list(self.situations),
            "reason": self.reason,
        }


def classify_mission(request: str, *, steps: int = 0) -> MissionClass:
    """Whether ``request`` warrants specialists, and which ones.

    ``steps`` is the number of actions the plan produced. A plan with several steps is
    labelling itself as more than a lookup, so ``multi_step`` is added — but only when
    the request did not already short-circuit as simple, because "open the calculator"
    against a two-action plan is still one intention with two mechanical steps.
    """
    text = " ".join(str(request or "").split())
    if not text:
        return MissionClass(simple=True, reason="an empty request needs no analysis")
    if _SIMPLE.match(text):
        # A single named launch is one intention however many mechanical steps the
        # planner emits for it — "open Calculator" often becomes launch-then-check.
        # The step count is not what makes a task complex; the question does.
        return MissionClass(
            simple=True,
            reason="a single launch or switch is one capability, not an investigation",
        )

    situations: list[str] = []
    fired: list[str] = []
    for pattern, names in _SIGNALS:
        match = pattern.search(text)
        if not match:
            continue
        fired.append(match.group(0).lower())
        for name in names:
            if name not in situations:
                situations.append(name)
    if steps > 1:
        situations.append("multi_step")

    # Dependencies mean a selected situation can pull in another; the supervisor
    # applies that, so trimming here is only about the ceiling.
    situations = situations[:MAX_SITUATIONS]
    if not situations or all(name == "multi_step" for name in situations):
        return MissionClass(
            simple=not situations,
            situations=tuple(situations),
            reason=(
                "several steps, but no question that needs a specialist"
                if situations
                else "no signal that this needs more than the planner"
            ),
        )
    return MissionClass(
        simple=False,
        situations=tuple(situations),
        reason="the request asks for: " + ", ".join(sorted(set(fired))) if fired
        else "the plan has several steps that depend on each other",
    )


__all__ = ["MAX_SITUATIONS", "MissionClass", "classify_mission"]
