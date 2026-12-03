"""S4: the legal check against the candidate rules, with the verbatim law text of each rule."""

from __future__ import annotations

from dataclasses import dataclass, field

from main_yadro.core_contract import CoreInput
from yadro.classify import Classification
from yadro.knowledge import Knowledge, Rule
from yadro.llm.base import TextPart
from yadro.llm.gateway import LLMGateway, LLMResult
from yadro.material import ChunkData, wrap
from yadro.prompts import prompt
from yadro.schemas import LegalOut, ViolationOut


@dataclass
class LegalResult:
    violations: list[ViolationOut]
    no_violation_rules: list[str]
    dropped: list[dict] = field(default_factory=list)
    notes: str | None = None


def rules_block(knowledge: Knowledge, rule_ids: list[str], gate: str) -> str:
    lines = ["RULES"]
    refs: list[str] = []
    for rid in rule_ids:
        r: Rule = knowledge.rules[rid]
        lines.append(f"RULE {r.id}: {r.title}")
        lines.append(f"Severity: {r.severity_for(gate)}")
        lines.append(f"Question: {r.question.strip()}")
        if r.notes_for_model.strip():
            lines.append(f"Notes: {r.notes_for_model.strip()}")
        lines.append(f"Law: {', '.join(r.source_refs)}")
        lines.append("")
        for ref in r.source_refs:
            if ref not in refs:
                refs.append(ref)
    lines.append("LAW TEXTS (verbatim from lex.uz)")
    for ref in refs:
        s = knowledge.sources[ref]
        head = f"[{ref}] {s.document}, {s.article}-modda" + (f". {s.title}" if s.title else "")
        body = "(matn hali yuklanmagan)" if s.is_todo else s.text.strip()
        lines.append(f"{head}\n{body}\n")
    return "\n".join(lines)


def facts_block(item: CoreInput, cls: Classification, facts: list[str]) -> str:
    src = item.source or {}
    lines = [
        "CONTEXT",
        f"Gate: {item.gate}; channel: {src.get('title') or '-'} (@{src.get('username') or '-'}), "
        f"category {item.extras.get('source_category') or '-'}",
        f"Classification: is_ad={cls.is_ad}, confidence={cls.ad_confidence}, categories={cls.categories}, "
        f"advertiser={cls.advertiser_guess or '-'}",
    ]
    if item.gate == "tv":
        from yadro.classify import TV_NOTE

        lines.append(TV_NOTE)
    if facts:
        lines.append("FACTS")
        lines.extend(f"- {x}" for x in facts)
    return "\n".join(lines)


async def legal_check(gateway: LLMGateway, knowledge: Knowledge, item: CoreInput, chunks: list[ChunkData],
                      cls: Classification, candidates: list[str], facts: list[str],
                      analysis_id: int | None, *, stage: str = "legal",
                      require_ad_evidence: bool = False) -> tuple[LegalResult, LLMResult]:
    parts = [
        TextPart(rules_block(knowledge, candidates, item.gate)),
        TextPart(facts_block(item, cls, facts)),
        TextPart(wrap(chunks)),
    ]
    instruction = prompt("legal")
    if require_ad_evidence:
        instruction += (
            "\nClassification in CONTEXT is provisional. Before applying a rule, verify that the material "
            "promotes the relevant product or service. A news report, warning or incidental mention does not "
            "establish advertising. Leave violations empty if the promotional intent or the material needed "
            "to establish a violation is missing, including details that could be present in unseen media."
        )
    res = await gateway.complete_json(stage, instruction, parts, LegalOut, analysis_id=analysis_id)
    allowed = set(candidates)
    kept, dropped = [], []
    for v in res.data.violations:
        if v.rule_id not in knowledge.rules:
            dropped.append({"rule_id": v.rule_id, "reason": "unknown rule", "quote": v.evidence_quote[:200]})
        elif v.rule_id not in allowed:
            dropped.append({"rule_id": v.rule_id, "reason": "not a candidate rule", "quote": v.evidence_quote[:200]})
        else:
            kept.append(v)
    no_viol = [r for r in res.data.no_violation_rules if r in allowed]
    return LegalResult(kept, no_viol, dropped, res.data.notes), res
