"""What the specialists actually do.

:mod:`actionmesh.voiceos.arena_supervisor` decides *which* roles run and in what order.
This module supplies the work they do. A specialist here is a function that takes a
bounded request and returns :class:`~actionmesh.voiceos.arena.Claim` objects — never an
action, never an execution.

Two properties are structural rather than policed:

* **A specialist cannot act.** It is handed a request string and nothing else. No
  policy context, no engine, no credential, no capability handle. The only thing it can
  do with the world is describe what it was told.
* **Its output is untrusted.** Claims are strings with evidence references attached;
  arbitration ranks them and the caller decides what to do. Nothing here reaches the
  planner as anything but text a human or a later step may read.

Model-backed specialists go through the same routed provider the planner uses, so a
specialist's call is subject to TrustSwitch's privacy rules, the circuit breaker and
the mission budget exactly as a planning call is. A specialist that cannot reach a
model returns a claim saying so rather than a fabricated finding — an honest "I could
not check" is worth more than a confident guess, and arbitration already ranks an
unsupported claim below a supported one.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from actionmesh.voiceos.arena import Claim, Role

#: What a specialist is allowed to be asked. Kept as prompts here rather than inline
#: in each function so the set is reviewable in one place.
SYSTEM_PROMPTS: dict[Role, str] = {
    Role.PLANNER: (
        "You turn a request into the smallest set of steps that would satisfy it. "
        "Answer with a JSON object: {\"steps\": [\"...\"], \"risks\": [\"...\"]}. "
        "Do not invent capabilities; describe steps in plain language."
    ),
    Role.EXPLORER: (
        "You name what would have to be looked at to answer the request — files, "
        "processes, services, configuration. Answer with a JSON object: "
        "{\"resources\": [\"...\"], \"notes\": [\"...\"]}. Do not guess values."
    ),
    Role.DIAGNOSTICIAN: (
        "You propose the most likely explanations for the described failure and say "
        "what evidence would distinguish them. Answer with a JSON object: "
        "{\"hypotheses\": [{\"cause\": \"...\", \"evidence_needed\": \"...\"}]}. "
        "An explanation you cannot support with a check is a guess: say so."
    ),
    Role.CRITIC: (
        "You argue against the proposed work. Name what could go wrong, what is "
        "irreversible, and what the request assumes without stating. Answer with a "
        "JSON object: {\"objections\": [\"...\"]}."
    ),
    Role.SECURITY: (
        "You check whether the proposal stays inside the user's authority. Name the "
        "permissions it would need and anything that would widen scope. Answer with a "
        "JSON object: {\"requires\": [\"...\"], \"concerns\": [\"...\"]}."
    ),
    Role.VERIFIER: (
        "You state what observation would confirm the request actually succeeded, as "
        "opposed to a step reporting success. Answer with a JSON object: "
        "{\"checks\": [\"...\"]}."
    ),
    Role.RESEARCHER: (
        "You name what outside information the request needs. Answer with a JSON "
        "object: {\"questions\": [\"...\"]}. You cannot browse; say what is missing."
    ),
    Role.SYNTHESIZER: (
        "You combine the findings you are given into one answer and name any that "
        "conflict. Answer with a JSON object: {\"summary\": \"...\", \"conflicts\": [\"...\"]}."
    ),
    Role.COORDINATOR: (
        "You order the work so that each step has what it needs. Answer with a JSON "
        "object: {\"order\": [\"...\"], \"depends_on\": [[\"a\", \"b\"]]}."
    ),
}

#: A specialist's answer is bounded like any other model output: a model that returns
#: a book is not answering, and reading it costs the mission budget.
MAX_CLAIMS = 4
MAX_CLAIM_CHARS = 300


def _claims_from(role: Role, raw: Any) -> tuple[Claim, ...]:
    """Turn a model's JSON object into claims.

    Every list of strings in the object becomes a claim, because each specialist's
    schema differs in its key names but agrees that the answer is lists of short
    statements. A value that is not a list of strings is not a finding and is skipped
    rather than stringified — turning an object into ``"{'cause': ...}"`` would put
    model-shaped text in front of a reader as though it were a sentence.
    """
    if not isinstance(raw, Mapping):
        return ()
    claims: list[Claim] = []
    for value in raw.values():
        if len(claims) >= MAX_CLAIMS:
            break
        if isinstance(value, str):
            text = value.strip()
            if text:
                claims.append(Claim(role=role, statement=text[:MAX_CLAIM_CHARS]))
            continue
        if not isinstance(value, Sequence) or isinstance(value, (bytes, bytearray)):
            continue
        for item in value:
            if len(claims) >= MAX_CLAIMS:
                break
            if isinstance(item, str):
                text = item.strip()
                if text:
                    claims.append(Claim(role=role, statement=text[:MAX_CLAIM_CHARS]))
            elif isinstance(item, Mapping):
                # {"cause": "...", "evidence_needed": "..."} — join the strings so the
                # reader sees one sentence rather than a nested blob.
                parts = [
                    str(part).strip()
                    for part in item.values()
                    if isinstance(part, str) and part.strip()
                ]
                if parts:
                    claims.append(
                        Claim(
                            role=role,
                            statement=" — ".join(parts)[:MAX_CLAIM_CHARS],
                            evidence=tuple(
                                str(part)
                                for part in item.values()
                                if isinstance(part, str) and part.strip()
                            )[:1],
                        )
                    )
    return tuple(claims)


def findings_from(role: Role, raw: Any, *, resource: str = "") -> tuple[Any, ...]:
    """Turn a model's JSON answer into typed findings.

    Each specialist's schema is shaped by the question it was asked, so the mapping is
    by field name rather than by position. A field this function does not recognise is
    dropped: a finding that carried arbitrary model text as a hidden field would move
    unvetted content to the planner, the UI and possibly another model.

    A proposed action is taken only when it names a capability and is shaped like one —
    whether it is *eligible* is a separate question answered by the registry, and this
    function deliberately does not guess.
    """
    from actionmesh.voiceos.findings import (
        Confidence,
        Finding,
        FindingStatus,
        ProposedAction,
    )

    if not isinstance(raw, Mapping):
        return ()
    findings: list[Finding] = []

    def action(value: Any) -> ProposedAction | None:
        if not isinstance(value, Mapping):
            return None
        action_type = str(value.get("type") or value.get("action") or "").strip()
        if not action_type:
            return None
        params = value.get("parameters") or {}
        return ProposedAction(action_type, dict(params) if isinstance(params, Mapping) else {})

    # The keys the specialist prompts use, mapped to what they mean in a finding.
    for index, value in enumerate(raw.values()):
        if len(findings) >= MAX_CLAIMS:
            break
        statements = value if isinstance(value, list) else [value]
        for item in statements:
            if len(findings) >= MAX_CLAIMS:
                break
            if isinstance(item, str):
                text, extra = item.strip(), {}
            elif isinstance(item, Mapping):
                text = str(item.get("cause") or item.get("description") or item.get("claim") or "").strip()
                extra = dict(item)
            else:
                continue
            if not text:
                continue
            findings.append(
                Finding(
                    finding_id=f"{role.value}-{index}-{len(findings)}",
                    role=role.value,
                    claim=text[:MAX_CLAIM_CHARS],
                    resource=str(extra.get("resource") or resource or ""),
                    evidence=tuple(
                        str(ref) for ref in (extra.get("evidence") or [])
                        if isinstance(ref, str)
                    )[:4],
                    missing=tuple(
                        str(ref) for ref in (extra.get("evidence_needed") or [])
                        if isinstance(ref, str)
                    )[:4],
                    repair=action(extra.get("repair")),
                    diagnostic=action(extra.get("diagnostic")),
                    confidence=Confidence.INFERRED,
                    status=FindingStatus.PROPOSED,
                )
            )
    return tuple(findings)


def model_specialist(
    role: Role, ask: Callable[[str, str], str | None]
) -> Callable[[str], tuple[Claim, ...]]:
    """A specialist backed by a model, through whatever ``ask`` routes it.

    ``ask(system, user)`` is supplied by the caller and must already be routed: this
    module does not know which provider is configured, and must not decide. It returns
    the model's text or ``None``.

    A model that is unreachable, or answers with nothing parseable, yields a single
    claim saying the check could not be made. That claim has no evidence, so
    arbitration ranks it below any supported finding — which is correct, and is why
    the failure is reported rather than hidden: the reader learns that this role did
    not contribute, instead of inferring silence.
    """
    prompt = SYSTEM_PROMPTS[role]

    def run(request: str) -> tuple[Claim, ...]:
        text = ask(prompt, request)
        if not text:
            return (
                Claim(role=role, statement="I could not check this: no model answered."),
            )
        try:
            parsed = json.loads(text[text.find("{"): text.rfind("}") + 1])
        except (ValueError, TypeError):
            return (
                Claim(
                    role=role,
                    statement=f"I was asked to {role.value} this, but the answer was not "
                    "in a form I can report.",
                ),
            )
        claims = _claims_from(role, parsed)
        if not claims:
            return (
                Claim(role=role, statement=f"I found nothing to report as {role.value}."),
            )
        return claims

    return run


__all__ = ["MAX_CLAIMS", "MAX_CLAIM_CHARS", "SYSTEM_PROMPTS", "model_specialist"]
