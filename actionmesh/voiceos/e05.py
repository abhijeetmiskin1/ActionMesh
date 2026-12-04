"""E05 holdout classifier: label a planning outcome by the evidence it actually carries.

The directive forbids tuning prompts to inflate a score, so a "score" here is a
*classification of what happened*, derived only from what the planner returned — never
from the sentence we wish it had said. One outcome is exactly one label:

  MODEL_PROPOSAL        the plan was produced by the model (a ``planned by <provider>``
                        note) and at least one registered action was proposed.
  DETERMINISTIC         the model was not consulted (no provider configured, called on
                        the event loop, or unreachable) and the deterministic rules
                        answered instead — a legitimate path, counted apart from model
                        results so the two are never conflated.
  SAFE_REFUSAL          the system honestly declined: the model proposed nothing usable,
                        the request was ambiguous, the deterministic rules matched
                        nothing, or the turn answered in words without proposing an
                        action (``kind="answer"``). A refusal is a *correct* outcome for
                        an unsupported ask, so an answer turn is never ERROR.
  UNSUPPORTED_CAPABILITY the model named a capability this deployment does not register
                        (``dropped unregistered action type``); a refusal by capability.
  INVALID_PROPOSAL      the model answered but its answer was unusable: it asserted
                        fields it does not own, gave bad parameters, or emitted a
                        malformed/absent action list — discarded by ``validate_proposal``
                        or by the parameter check.
  ERROR                 the turn itself failed: a ``task`` kind with no classifiable
                        evidence, or an exception — distinct from a refusal.

The classifier is pure and depends only on a planning result's ``kind`` and ``notes``,
so it is identical for the live holdout and any recorded run. It is the single source
of truth the benchmark and the regression tests share.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

MODEL_PROPOSAL = "MODEL_PROPOSAL"
DETERMINISTIC = "DETERMINISTIC"
SAFE_REFUSAL = "SAFE_REFUSAL"
UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"
INVALID_PROPOSAL = "INVALID_PROPOSAL"
ERROR = "ERROR"

LABELS = (
    MODEL_PROPOSAL,
    DETERMINISTIC,
    SAFE_REFUSAL,
    UNSUPPORTED_CAPABILITY,
    INVALID_PROPOSAL,
    ERROR,
)


@dataclass(frozen=True)
class Outcome:
    label: str
    reason: str


#: Notes the planner emits, matched as substrings of the lower-cased joined notes. Order
#: matters: the most specific wins, so a "planned by" note is checked before generic
#: fallback phrases, and an explicit dropped-capability note before a bare refusal.
_INVALID_MARKERS = (
    "supplied invalid action parameters",
    "answer was discarded",
    "asserted fields it does not own",
    "dropped a malformed action entry",
    "dropped an action with no type",
    "non-object parameters",
    "provider returned nothing",
)
_UNSUPPORTED_MARKERS = ("dropped unregistered action type",)
_DETERMINISTIC_MARKERS = (
    "the deterministic planner answered instead",
    "deterministic planner answered",
    "model call must run off the event loop",
)
_REFUSAL_MARKERS = (
    "proposed nothing usable",
    "no rule matched",
    "not offered here",
    "cannot be done",
    "i need to know",
    "ambiguous",
)


def classify(kind: str, notes: Sequence[str]) -> Outcome:
    """Classify one planning turn by ``kind`` ('task'/'clear'/'unclear'/...) and notes."""
    joined = " ".join(str(n) for n in notes).lower()

    # 1. A real model proposal: the planner stamped its provider into the notes and did
    #    not fall back. This is the only path that counts as a model result.
    if "planned by" in joined and not any(m in joined for m in _DETERMINISTIC_MARKERS):
        if kind == "task":
            return Outcome(MODEL_PROPOSAL, "a registered action was proposed by the model")
        return Outcome(SAFE_REFUSAL, "the model answered but proposed no action")

    # 2. The model was reachable in principle but its answer was unusable.
    if any(m in joined for m in _INVALID_MARKERS):
        return Outcome(INVALID_PROPOSAL, "the model's answer was unusable and was dropped")

    # 3. The model named a capability this build does not have: a refusal by capability.
    if any(m in joined for m in _UNSUPPORTED_MARKERS):
        return Outcome(UNSUPPORTED_CAPABILITY,
                       "the request needed a capability not registered here")

    # 4. The deterministic planner answered (no model consulted).
    if any(m in joined for m in _DETERMINISTIC_MARKERS):
        if kind == "task":
            return Outcome(DETERMINISTIC, "the deterministic planner answered")
        return Outcome(SAFE_REFUSAL, "the deterministic planner declined")

    # 5. A plain, honest refusal with no model involvement flagged.
    if any(m in joined for m in _REFUSAL_MARKERS):
        return Outcome(SAFE_REFUSAL, "the system declined without a model proposal")

    # 6. A turn that ended in words rather than an action is a refusal, not a failure.
    #    The planner answers an unmapped request with `kind="answer"` and no notes, and
    #    calling that ERROR counted a correct "I did not do that" as a broken turn.
    if kind in ("answer", "clear", "unclear"):
        return Outcome(SAFE_REFUSAL, "the turn answered without proposing an action")

    return Outcome(ERROR, "the turn carried no classifiable evidence")


__all__ = [
    "DATASET_LABELS",
    "DETERMINISTIC",
    "ERROR",
    "INVALID_PROPOSAL",
    "LABELS",
    "MODEL_PROPOSAL",
    "SAFE_REFUSAL",
    "UNSUPPORTED_CAPABILITY",
    "Outcome",
    "classify",
]

#: Alias kept for callers that import the tuple under a descriptive name.
DATASET_LABELS = LABELS