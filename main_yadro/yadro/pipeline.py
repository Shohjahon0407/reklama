"""One item through S0-S8: triage, extract, features, classify, select rules, registry facts, legal
check, verify quotes, score, summarise, save.

In minimal mode, queue items are screened locally and selected signals go straight to legal review.
In full mode, triage (yadro/triage.py) decides how much of the pipeline an item gets: `skip` uses no
model call, `cheap` classifies the post text only and escalates to the full path when it looks like
an ad, `full` runs everything. Manual and evaluation runs always take the full path."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, select, update
from sqlalchemy.orm import sessionmaker

from main_yadro.core_contract import CoreInput
from yadro import prefilter
from yadro.classify import Classification, classify
from yadro.config import Settings
from yadro.db.models import Analysis, ApiCall, Chunk, RegistryCheck, SourceScope, Violation
from yadro.extract.cache import ExtractionCache
from yadro.extract.image import ImageExtractor
from yadro.extract.text import normalize
from yadro.extract.video import VideoExtractor
from yadro.knowledge import Knowledge
from yadro.legal_check import LegalResult, legal_check
from yadro.llm.base import ProviderUnavailableError, TextPart
from yadro.llm.gateway import LLMGateway, LLMResult
from yadro.material import ChunkData, audio_source_id, frame_source_id, image_source_id, render
from yadro.precedents import Precedents
from yadro.prompts import prompt, prompt_version
from yadro.registries import (SERVICE_LABELS, Check, check_subject, load_registries, review_reasons, scrub,
                              strong_evidence, subject_from_item, umra_signal)
from yadro.schemas import SummaryOut
from yadro.scoring import Scored, risk
from yadro.triage import Triage, triage
from yadro.verify import verify_quote

log = logging.getLogger(__name__)
PIPELINE_VERSION = "3"
TRIAGED_TRIGGERS = {"queue", "dry"}
SCOPE_CACHE_SEC = 600


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Outcome:
    analysis_id: int
    is_ad: bool | None
    risk_level: str
    violations: int
    verified: int
    cost_usd: float
    duration_ms: int
    tier: str = "full"  # the path actually taken: skip, cheap, full (cheap escalated -> full)


@dataclass
class _Run:
    stages: dict = field(default_factory=dict)
    models: dict = field(default_factory=dict)

    def stage(self, name: str, status: str, started: float | None = None, **info) -> None:
        entry = {"status": status, **info}
        if started is not None:
            entry["ms"] = int((time.monotonic() - started) * 1000)
        self.stages[name] = entry

    def model(self, stage: str, res: LLMResult) -> None:
        self.models[stage] = res.model + (" (cache)" if res.from_cache else "")


class Pipeline:
    def __init__(self, settings: Settings, knowledge: Knowledge, gateway: LLMGateway, stt_chain: list,
                 session_factory: sessionmaker, registries: dict | None = None):
        self.settings = settings
        self.knowledge = knowledge
        self.gateway = gateway
        self.Session = session_factory
        self.registries = registries if registries is not None else load_registries(settings.knowledge_dir)
        cache = ExtractionCache(session_factory)
        self.images = ImageExtractor(settings, gateway, cache)
        self.videos = VideoExtractor(settings, gateway, cache, stt_chain)
        self.precedents = Precedents.load(settings.knowledge_dir)
        self.version = f"{PIPELINE_VERSION}-{prompt_version()}"
        self._scopes: dict[tuple[str, str], str] = {}
        self._scopes_at = 0.0

    # --- public ---------------------------------------------------------------------------

    async def analyze(self, item: CoreInput, trigger: str = "queue", eval_run_id: int | None = None, *,
                      paid_slot: Callable[[], AbstractAsyncContextManager] | None = None) -> Outcome:
        if trigger in TRIAGED_TRIGGERS and self.settings.analysis.mode_for(item.gate) == "minimal":
            return await self._minimal(item, trigger, paid_slot)
        started = time.monotonic()
        aid = self._start(item, trigger, eval_run_id)
        run = _Run()
        try:
            tri = self._triage(item, aid, run, apply=trigger in TRIAGED_TRIGGERS and self.settings.triage.enabled)
            if tri is not None and tri.tier == "skip":
                return self._skip(item, aid, run, started, tri)
            if tri is not None and tri.tier == "cheap":
                out = await self._cheap(item, aid, run, started)
                if out is not None:
                    return out
            return await self._analyze(item, aid, run, started)
        except BaseException as e:  # cancellation (timeout, shutdown) included: never leave "running"
            self._fail(aid, e, run, started)
            raise

    async def _minimal(self, item: CoreInput, trigger: str,
                       paid_slot: Callable[[], AbstractAsyncContextManager] | None) -> Outcome:
        started = time.monotonic()
        chunks = self._text_chunks(item)
        feats = prefilter.features(chunks, self.knowledge, item.entities)
        cfg = self.settings.analysis
        sel = (prefilter.minimal_rules(feats, self.knowledge, item.gate, cfg.minimal_min_severity)
               if chunks else prefilter.Selection([], False, "minimal: no text or metadata"))
        slot = paid_slot() if sel.run_legal and paid_slot else nullcontext()
        async with slot:
            aid = self._start(item, trigger, None, scope=self._scope(item))
            run = _Run()
            try:
                run.stage("screening", "ok", started, mode="minimal", candidates=sel.candidates)
                gaps = self._untouched_media(item, "minimal: faqat matn va metadata tekshirildi")
                categories = list(dict.fromkeys(self.knowledge.rules[r].category for r in sel.candidates))
                marked_ad = True if feats.ad_marker == "reklama" else None
                cls = Classification(marked_ad, None, categories, None, "minimal: local screening")
                return await self._review(item, aid, run, started, chunks, gaps, feats, cls, sel, minimal=True)
            except BaseException as e:
                status = "deferred" if isinstance(e, ProviderUnavailableError) else "error"
                self._fail(aid, e, run, started, status=status)
                raise

    # --- triage ---------------------------------------------------------------------------

    def _triage(self, item: CoreInput, aid: int, run: _Run, apply: bool) -> Triage | None:
        """Records the triage decision; returns it when it changes the path (None = full)."""
        hits = self.precedents.match(item)
        tri = triage(item, self.knowledge, hits, self.settings.triage.control_pct)
        scope = self._scope(item)
        with self.Session.begin() as s:
            s.execute(update(Analysis).where(Analysis.id == aid).values(
                triage_tier=tri.tier, triage_score=tri.score, triage_reasons=tri.reasons,
                triage_control=tri.control, scope=scope, precedent_hits=hits or None))
        run.stage("triage", "ok", None, tier=tri.tier, score=tri.score, control=tri.control, applied=apply,
                  precedents=[h["name"] for h in hits])
        if not apply or tri.runs_full:
            return None
        return tri

    def _scope(self, item: CoreInput) -> str | None:
        now = time.monotonic()
        if now - self._scopes_at > SCOPE_CACHE_SEC:
            with self.Session() as s:
                self._scopes = {(r.gate, r.username): r.scope for r in s.scalars(select(SourceScope))}
            self._scopes_at = now
        username = ((item.source or {}).get("username") or "").lower()
        return self._scopes.get((item.gate, username))

    def _text_chunks(self, item: CoreInput) -> list[ChunkData]:
        chunks = []
        if item.text.strip():
            chunks.append(ChunkData("post_text", "post_text", normalize(item.text)))
        meta = post_meta_text(item.extras)
        if meta:
            chunks.append(ChunkData("post_meta", "post_meta", meta))
        return chunks

    @staticmethod
    def _untouched_media(item: CoreInput, reason: str) -> list[dict]:
        gaps = [{"type": m.type, "kind": m.kind, "sha256": m.sha256, "reason": reason} for m in item.media]
        for mm in item.missing_media:
            gaps.append({"type": mm.type, "kind": mm.kind, "status": mm.status, "reason": mm.reason,
                         "downloadable": mm.downloadable})
        return gaps

    def _skip(self, item: CoreInput, aid: int, run: _Run, started: float, tri: Triage) -> Outcome:
        chunks = self._text_chunks(item)
        feats = prefilter.features(chunks, self.knowledge, item.entities)
        cls = Classification(None, None, [], None, "triage: skip")
        sel = prefilter.Selection([], False, "triage: skip")
        summary = "triage: o'tkazildi (" + "; ".join(tri.reasons[:3]) + "). Model chaqirilmadi."
        gaps = self._untouched_media(item, "triage: skip")
        duration = int((time.monotonic() - started) * 1000)
        self._finish(aid, item, chunks, gaps, bool(gaps), feats, cls, sel, LegalResult([], []), [], [],
                     "none", 0.0, summary, run, duration)
        return Outcome(aid, None, "none", 0, 0, 0.0, duration, tier="skip")

    async def _cheap(self, item: CoreInput, aid: int, run: _Run, started: float) -> Outcome | None:
        """Text-only classification; None means "escalate to the full path"."""
        chunks = self._text_chunks(item)
        if not any(c.text.strip() for c in chunks):
            run.stage("cheap", "skipped", None, reason="no text to classify", escalated=True)
            return None
        t = time.monotonic()
        feats = prefilter.features(chunks, self.knowledge, item.entities)
        cls, res = await classify(self.gateway, self.knowledge, item, chunks, feats, aid)
        run.model("classify_cheap", res)
        why = []
        if cls.is_ad and (cls.ad_confidence or 0) >= self.settings.gating.min_ad_confidence:
            why.append(f"ad {cls.ad_confidence:.2f}")
        if feats.ad_marker:
            why.append(f"ad marker ({feats.ad_marker})")
        if feats.strong_hits:
            why.append("strong signal: " + ", ".join(sorted(feats.strong_hits)))
        run.stage("cheap", "ok", t, is_ad=cls.is_ad, ad_confidence=cls.ad_confidence, escalated=bool(why),
                  reason="; ".join(why) or "not an ad by the post text")
        if why:
            return None
        sel = prefilter.Selection([], False, "triage: cheap, not escalated")
        gaps = self._untouched_media(item, "triage: cheap (media not analysed)")
        summary = scrub(await self._summary(item, cls, sel, [], [], aid, run))
        if gaps:
            summary += " Arzon tekshiruv: faqat post matni ko'rildi, media tahlil qilinmadi."
        duration = int((time.monotonic() - started) * 1000)
        self._finish(aid, item, chunks, gaps, bool(gaps), feats, cls, sel, LegalResult([], []), [], [],
                     "none", 0.0, summary, run, duration)
        return Outcome(aid, cls.is_ad, "none", 0, 0, self._cost(aid)[0], duration, tier="cheap")

    # --- stages ---------------------------------------------------------------------------

    async def _analyze(self, item: CoreInput, aid: int, run: _Run, started: float) -> Outcome:
        s = self.settings
        t = time.monotonic()
        chunks, gaps = await self._extract(item, aid, run)
        run.stage("extract", "ok", t, chunks=len(chunks), gaps=len(gaps))

        t = time.monotonic()
        feats = prefilter.features(chunks, self.knowledge, item.entities)
        run.stage("features", "ok", t)

        t = time.monotonic()
        if any(c.text.strip() or c.visual_description for c in chunks):
            cls, res = await classify(self.gateway, self.knowledge, item, chunks, feats, aid)
            run.model("classify", res)
            run.stage("classify", "ok", t)
        else:
            cls = Classification(None, None, [], None, "material has no text")
            run.stage("classify", "skipped", t, reason="no text")

        sel = prefilter.select_rules(feats, self.knowledge, cls.is_ad, cls.ad_confidence, cls.categories,
                                     s.gating.min_ad_confidence)
        return await self._review(item, aid, run, started, chunks, gaps, feats, cls, sel)

    async def _review(self, item: CoreInput, aid: int, run: _Run, started: float, chunks: list[ChunkData],
                      gaps: list[dict], feats: prefilter.Features, cls: Classification, sel: prefilter.Selection,
                      *, minimal: bool = False) -> Outcome:
        s = self.settings
        run.stage("select_rules", "ok", None, candidates=sel.candidates, run_legal=sel.run_legal, reason=sel.reason)

        checks = self._registry(item, cls, sel, run)

        legal = LegalResult([], [])
        if sel.run_legal:
            t = time.monotonic()
            facts = self._facts(feats, checks, cls)
            if minimal:
                facts.append("Minimal rejim: post matni va metadata ko'rildi. Rasm va video tekshirilmadi.")
            stage = s.analysis.minimal_legal_stage if minimal else "legal"
            legal, res = await legal_check(self.gateway, self.knowledge, item, chunks, cls, sel.candidates, facts, aid,
                                           stage=stage, require_ad_evidence=minimal)
            run.model("legal", res)
            run.stage("legal_check", "ok", t, violations=len(legal.violations), dropped=len(legal.dropped))
        else:
            run.stage("legal_check", "skipped", None, reason=sel.reason)

        t = time.monotonic()
        violations = self._verify(item, chunks, legal, checks)
        run.stage("verify", "ok", t, verified=sum(v.verified_evidence for v in violations),
                  unverified=sum(not v.verified_evidence for v in violations))

        scored = [Scored(v.severity, v.confidence, v.verified_evidence) for v in violations]
        level, score = risk(scored, s.scoring)
        boosts = [b for b in (self._fraud_boost(violations, feats), umra_signal(checks)) if b]
        if boosts and level != "high":
            run.stage("scoring", "ok", None, base_level=level, boosted_to="high", reason="; ".join(boosts))
            level = "high"
            score = max(score, round(s.scoring.thresholds["high"] / (max(s.scoring.weights.values()) or 1), 4))
        elif boosts:
            run.stage("scoring", "ok", None, level=level, reason="; ".join(boosts))
        else:
            run.stage("scoring", "ok", None, level=level)

        t = time.monotonic()
        if minimal:
            summary = self._minimal_summary(sel, violations, bool(gaps))
        else:
            summary = await self._summary(item, cls, sel, violations, scored, aid, run)
        summary = scrub(" ".join(x for x in (summary, registry_note(checks)) if x))
        run.stage("summary", "ok", t)

        duration = int((time.monotonic() - started) * 1000)
        self._finish(aid, item, chunks, gaps, bool(gaps), feats, cls, sel, legal, violations, checks,
                     level, score, summary, run, duration)
        cost = self._cost(aid)[0]
        return Outcome(aid, cls.is_ad, level, len(violations), sum(v.verified_evidence for v in violations),
                       cost, duration, tier="minimal" if minimal else "full")

    def _minimal_summary(self, sel: prefilter.Selection, violations: list[Violation], has_media: bool) -> str:
        titles = list(dict.fromkeys(self.knowledge.rules[v.rule_id].title for v in violations if v.verified_evidence))
        if titles:
            summary = "Minimal tahlilda quyidagi signallar tekshiruvga ajratildi. " + ", ".join(titles) + "."
            if any(v.verified_evidence and not v.source_verified for v in violations):
                summary += " Tegishli huquqiy manba hali inson tomonidan tasdiqlanmagan."
        elif sel.run_legal:
            summary = "Minimal tahlilda tanlangan qoidalar bo'yicha dalilli signal topilmadi."
        else:
            summary = "Mahalliy saralashda kuchli xavf signali topilmadi."
        if has_media:
            summary += " Rasm, video va boshqa fayllar tahlil qilinmadi."
        return summary

    def _registry(self, item: CoreInput, cls: Classification, sel: prefilter.Selection, run: _Run) -> list[Check]:
        """Registry checks for the licensed service the ad offers (classify: service_requires_license), and
        for registry-based rules among the candidates even when no such service was named."""
        s = self.settings
        service = cls.service_requires_license or "none"
        confident_ad = bool(cls.is_ad) and (cls.ad_confidence or 0) >= s.gating.min_ad_confidence
        uses_registry = any(self.knowledge.rules[r].uses_registry for r in sel.candidates)
        if not ((service != "none" and (confident_ad or sel.run_legal)) or (sel.run_legal and uses_registry)):
            run.stage("registry", "skipped", None, service=service)
            return []
        t = time.monotonic()
        subject = subject_from_item(item, service, cls.advertiser_name, cls.license_text)
        checks = check_subject(self.registries, subject, s.registries)
        run.stage("registry", "ok", t, service=service, results={c.registry: c.result for c in checks},
                  needs_review=any(c.needs_review for c in checks))
        return checks

    def _fraud_boost(self, violations: list[Violation], feats: prefilter.Features) -> str | None:
        """FRAUD_INVEST violation (verified, scoring at least `low`) + referral link + income promise -> high."""
        cfg = self.settings.scoring
        flags = feats.flags
        if not (flags["ref_link"] and flags["income_promise"]):
            return None
        for v in violations:
            if (v.category == "FRAUD_INVEST" and v.verified_evidence
                    and round(cfg.weights.get(v.severity, 0) * v.confidence, 6) >= cfg.thresholds["low"]):
                return f"{v.rule_id} + ref_link + income_promise"
        return None

    async def _extract(self, item: CoreInput, aid: int, run: _Run) -> tuple[list[ChunkData], list[dict]]:
        chunks: list[ChunkData] = self._text_chunks(item)
        gaps: list[dict] = []

        videos = [m for m in item.media if m.type == "video"]
        language = _stt_language(item.extras.get("language_hint"))
        video_results = await asyncio.gather(*(
            self.videos.extract(m.sha256, Path(m.local_path), aid, language) for m in videos))
        analysed_video_positions = set()
        for m, vt in zip(videos, video_results):
            if vt.transcript:
                chunks.append(ChunkData(audio_source_id(m.sha256), "video_audio", vt.transcript,
                                        language=vt.transcript_language, media_sha256=m.sha256,
                                        extraction_id=vt.transcript_extraction_id))
            for fr in vt.frames:
                chunks.append(ChunkData(frame_source_id(m.sha256, fr.index), "video_frame", fr.text,
                                        visual_description=fr.visual_description, media_sha256=m.sha256,
                                        frame_index=fr.index, extraction_id=fr.extraction_id,
                                        meta={"time_sec": fr.time_sec}))
            if vt.frames:
                analysed_video_positions.add(m.position)
            if vt.stt_status in ("skipped:no_provider", "error"):
                gaps.append({"type": "video", "sha256": m.sha256, "part": "audio", "reason": f"stt {vt.stt_status}"})
            if vt.frames_status == "error":
                gaps.append({"type": "video", "sha256": m.sha256, "part": "frames", "reason": "; ".join(vt.errors)})
            run.models.update({f"video_{k}": v for k, v in vt.models.items()})
            if vt.stt_status == "ok":
                self._record_stt(aid, vt)

        images = [m for m in item.media if m.type == "image"
                  and not (m.kind == "video_thumb" and m.meta.get("thumb_of_position") in analysed_video_positions)]
        image_results = await asyncio.gather(*(self.images.extract(m.sha256, Path(m.local_path), aid) for m in images))
        seen = set()
        for m, it in zip(images, image_results):
            if m.sha256 in seen:
                continue
            seen.add(m.sha256)
            if it.ok:
                chunks.append(ChunkData(image_source_id(m.sha256), "image", it.text,
                                        visual_description=it.visual_description, language=it.language,
                                        media_sha256=m.sha256, extraction_id=it.extraction_id,
                                        meta={"kind": m.kind}))
                if it.model:
                    run.models["vision"] = it.model
            else:
                gaps.append({"type": "image", "sha256": m.sha256, "reason": it.error})
        for m in item.media:
            if m.type == "document":
                gaps.append({"type": "document", "sha256": m.sha256, "reason": "documents are not analysed"})
        for mm in item.missing_media:
            gaps.append({"type": mm.type, "kind": mm.kind, "status": mm.status, "reason": mm.reason,
                         "downloadable": mm.downloadable})
        return chunks, gaps

    def _facts(self, feats: prefilter.Features, checks: list[Check], cls: Classification) -> list[str]:
        facts = []
        if feats.foreign_currency:
            facts.append("Avtomatik tekshiruv: chet el valyutasi belgilari topildi: "
                         + "; ".join(feats.foreign_currency[:5]))
        lang = feats.language
        if lang.get("words"):
            facts.append(f"Avtomatik tekshiruv: so'zlar bo'yicha tillar ulushi {lang.get('shares')}; "
                         f"davlat tilidagi matn {'bor' if lang.get('has_state_language') else 'topilmadi'}")
        if feats.ad_marker:
            facts.append(f"Avtomatik tekshiruv: postda reklama belgisi bor ({feats.ad_marker})")
        if feats.ref_links or feats.affiliate_ids:
            facts.append("Avtomatik tekshiruv: postda referal (hamkorlik) havolasi bor: "
                         + "; ".join((feats.affiliate_ids + feats.ref_links)[:4]))
        if feats.promo_codes:
            facts.append("Avtomatik tekshiruv: promokodlar: " + ", ".join(feats.promo_codes[:5]))
        if feats.installer_files:
            facts.append("Avtomatik tekshiruv: postga o'rnatish fayli biriktirilgan (yuklab olinmagan): "
                         + ", ".join(feats.installer_files[:3]))
        for domain in feats.risky_domains[:3]:
            row = self.knowledge.risky_domains.get(domain) or {}
            facts.append(f"Avtomatik tekshiruv: {domain} xavfli domenlar ro'yxatida ({row.get('note') or '-'}; "
                         f"kuzatilgan: {row.get('source_url') or '-'}; tasdiqlanmagan)")
        if feats.income_promise:
            facts.append("Avtomatik tekshiruv: daromad va'dasiga o'xshash ibora: " + "; ".join(feats.income_promise[:3]))
        service = cls.service_requires_license or "none"
        if service != "none":
            facts.append(f"Klassifikator: reklama qilingan xizmat litsenziya yoki reyestr talab qiladigan turga "
                         f"kiradi: {SERVICE_LABELS.get(service, service)}; reklama beruvchi: "
                         f"{cls.advertiser_name or '-'} ({cls.advertiser_type})")
        if cls.license_text:
            facts.append(f"Materialda litsenziya haqida yozilgan: {cls.license_text!r}")
        facts.extend(c.fact() for c in checks)
        return facts

    def _verify(self, item: CoreInput, chunks: list[ChunkData], legal: LegalResult,
                checks: list[Check]) -> list[Violation]:
        out = []
        strong_miss = strong_evidence(checks)
        checked = [c for c in checks if c.details.get("reason") not in ("service_none", "no_registry_for_service")]
        registry_review = any(c.needs_review for c in checks)
        for v in legal.violations:
            rule = self.knowledge.rules[v.rule_id]
            vr = verify_quote(v.evidence_quote, v.evidence_source, chunks, self.settings.verify)
            confidence = min(max(v.confidence, 0.0), 1.0)
            if rule.uses_registry and checks and not strong_miss:
                confidence = min(confidence, 0.5)
            # A registry-based violation is settled by a person whenever the registry left anything open
            # (no_match, ambiguous, expired, list unavailable) or no list could be checked at all.
            needs_review = rule.uses_registry and (registry_review or not checked)
            out.append(Violation(
                rule_id=rule.id, category=rule.category, severity=rule.severity_for(item.gate),
                severity_base=rule.severity, evidence_quote=v.evidence_quote, evidence_source=v.evidence_source,
                matched_source=vr.matched_source, verified_evidence=vr.verified, match_score=vr.score,
                match_method=vr.method, match_start=vr.start, match_end=vr.end, matched_text=vr.matched_text,
                explanation=scrub(v.explanation), confidence=confidence, source_refs=list(rule.source_refs),
                source_verified=all(self.knowledge.sources[r].verified for r in rule.source_refs),
                fine_ref=rule.fine_ref, needs_review=needs_review, confirmed=vr.verified and not needs_review,
            ))
            if not vr.verified:
                log.info("%s: unverified quote for %s: %r (%s)", item.item_id[:8], rule.id,
                         v.evidence_quote[:80], vr.reason)
        return out

    async def _summary(self, item: CoreInput, cls: Classification, sel: prefilter.Selection,
                       violations: list[Violation], scored: list[Scored], aid: int, run: _Run) -> str:
        if cls.is_ad is None:
            return "Materialda tahlil qilinadigan matn yoki tasvir topilmadi."
        if not cls.is_ad and not sel.run_legal:
            conf = f" (ishonch {cls.ad_confidence:.2f})" if cls.ad_confidence is not None else ""
            return f"Material reklama deb topilmadi{conf}. {cls.reason or ''}".strip()
        unverified = sum(not v.verified_evidence for v in violations)
        tail = f" {unverified} ta iqtibos materialda tasdiqlanmadi va hisobga olinmadi." if unverified else ""
        weights = self.settings.scoring.weights
        counted_ok = [v for v in violations if v.verified_evidence and weights.get(v.severity, 0) > 0]
        if not sel.run_legal:
            return (f"Reklama ({', '.join(cls.categories) or 'OTHER'}); tekshiriladigan qoida signallari "
                    "topilmadi.")
        if not counted_ok:
            return "Reklama; tekshirilgan qoidalar bo'yicha tasdiqlangan buzilish belgisi topilmadi." + tail
        lines = [f"Reklama beruvchi (taxmin): {cls.advertiser_guess or '-'}; toifalar: {', '.join(cls.categories)}"]
        for v in counted_ok:
            rule = self.knowledge.rules[v.rule_id]
            lines.append(f"- {rule.title} (darajasi: {v.severity}, ishonch {v.confidence:.2f}); iqtibos: "
                         f"\"{v.evidence_quote}\"; izoh: {v.explanation}")
        res = await self.gateway.complete_json("summary", prompt("summary"), [TextPart("\n".join(lines))],
                                               SummaryOut, analysis_id=aid)
        run.model("summary", res)
        text = res.data.summary_uz.strip()
        if any(not v.source_verified for v in counted_ok):
            text += " Eslatma: tegishli modda matni hali inson tomonidan lex.uz bilan solishtirib tasdiqlanmagan."
        return text + tail

    # --- persistence ----------------------------------------------------------------------

    def _start(self, item: CoreInput, trigger: str, eval_run_id: int | None, *, scope: str | None = None) -> int:
        with self.Session.begin() as s:
            a = Analysis(item_id=item.item_id, gate=item.gate, evidence_snapshot_id=item.evidence_snapshot_id,
                         trigger=trigger, eval_run_id=eval_run_id, status="running", started_at=utcnow(), scope=scope,
                         rules_version=self.knowledge.version, pipeline_version=self.version)
            s.add(a)
            s.flush()
            return a.id

    def _record_stt(self, aid: int, vt) -> None:
        with self.Session.begin() as s:
            provider, _, model = (vt.models.get("stt") or "stt:-").partition(":")
            s.add(ApiCall(analysis_id=aid, stage="stt", provider=provider, model=model or "-",
                          request_hash=f"stt:{vt.sha256}", cost_usd=vt.cost_usd, status="ok"))

    def _cost(self, aid: int) -> tuple[float, int, int, int]:
        with self.Session() as s:
            row = s.execute(select(func.coalesce(func.sum(ApiCall.cost_usd), 0.0),
                                   func.coalesce(func.sum(ApiCall.tokens_in), 0),
                                   func.coalesce(func.sum(ApiCall.tokens_out + ApiCall.thinking_tokens), 0),
                                   func.coalesce(func.sum(ApiCall.cached_tokens), 0))
                            .where(ApiCall.analysis_id == aid)).one()
        return float(row[0]), int(row[1]), int(row[2]), int(row[3])

    def _finish(self, aid, item, chunks, gaps, media_not_analyzed, feats, cls, sel, legal, violations, checks,
                level, score, summary, run, duration) -> None:
        cost, tin, tout, cached = self._cost(aid)
        with self.Session.begin() as s:
            a = s.get(Analysis, aid)
            for n, c in enumerate(chunks):
                a.chunks.append(Chunk(ord=n, source_id=c.source_id, kind=c.kind, media_sha256=c.media_sha256,
                                      frame_index=c.frame_index, text=c.text, text_latin=c.text_latin,
                                      visual_description=c.visual_description, language=c.language,
                                      extraction_id=c.extraction_id))
            reg_rows = [RegistryCheck(**c.columns()) for c in checks]
            a.registry_checks.extend(reg_rows)
            a.violations.extend(violations)
            s.flush()
            if reg_rows:
                ids = [r.id for r in reg_rows]
                for v in violations:
                    if self.knowledge.rules[v.rule_id].uses_registry:
                        v.registry_check_ids = ids
            a.status = "done"
            a.finished_at = utcnow()
            a.is_ad, a.ad_confidence, a.categories = cls.is_ad, cls.ad_confidence, cls.categories
            a.advertiser_guess = cls.advertiser_name
            a.advertiser = cls.advertiser() if cls.is_ad is not None else None
            reasons = review_reasons(checks)
            if not reasons:
                reasons = [f"{v.rule_id}: reyestr bo'yicha tasdiqlanmagan" for v in violations if v.needs_review]
            a.needs_review = bool(reasons) or any(v.needs_review for v in violations)
            a.review_reasons = reasons or None
            a.risk_level, a.risk_score, a.summary_uz = level, score, summary
            a.combined_text = render(chunks)
            a.language_stats = feats.language
            a.media_not_analyzed, a.media_gaps = media_not_analyzed, gaps
            a.prefilter = feats.to_json()
            a.candidate_rules = sel.candidates
            a.dropped_violations = legal.dropped
            a.stages = run.stages
            a.models = {**run.models, **{f"cfg_{k}": v.model for k, v in self.settings.llm.stages.items()}}
            a.cost_usd, a.tokens_in, a.tokens_out, a.cache_read_tokens = cost, tin, tout, cached
            a.duration_ms = duration
            a.error = None

    def _fail(self, aid: int, e: BaseException, run: _Run, started: float, *, status: str = "error") -> None:
        try:
            cost, tin, tout, cached = self._cost(aid)
            with self.Session.begin() as s:
                s.execute(update(Analysis).where(Analysis.id == aid).values(
                    status=status, finished_at=utcnow(), error=f"{type(e).__name__}: {e}"[:2000],
                    stages=run.stages, models=run.models, cost_usd=cost, tokens_in=tin, tokens_out=tout,
                    cache_read_tokens=cached, duration_ms=int((time.monotonic() - started) * 1000)))
        except Exception:  # the original error matters more than a failed bookkeeping write
            log.exception("could not record the failure of analysis %s", aid)

    def mark_superseded(self, aid: int) -> None:
        with self.Session.begin() as s:
            s.execute(update(Analysis).where(Analysis.id == aid).values(status="superseded"))


def registry_note(checks: list[Check]) -> str:
    """One sentence for the summary: what the registries said, in the fixed wording."""
    reasons = review_reasons(checks)
    if reasons:
        return "Reyestr: " + "; ".join(reasons) + ". Inspektor ko'rib chiqishi kerak."
    found = [c for c in checks if c.result == "match"]
    if found:
        c = found[0]
        return f"Reyestr: {SERVICE_LABELS.get(c.service, c.service)} - rasmiy ro'yxatda topildi ({c.registry})."
    return ""


def post_meta_text(extras: dict) -> str:
    lines = []
    for b in extras.get("buttons") or []:
        text, url = (b or {}).get("text"), (b or {}).get("url")
        if text or url:
            lines.append(f"Tugma: {text or ''} -> {url or ''}".strip())
    lp = extras.get("link_preview") or {}
    if lp:
        parts = [lp.get("site_name"), lp.get("title"), lp.get("description"), lp.get("url")]
        lines.append("Havola ko'rinishi: " + " | ".join(p for p in parts if p))
    poll = extras.get("poll") or {}
    if poll:
        opts = "; ".join(o.get("text") or "" for o in poll.get("options") or [])
        lines.append(f"So'rovnoma: {poll.get('question') or ''} — {opts}")
    if extras.get("forwarded_from"):
        lines.append(f"Forward manbasi: {extras['forwarded_from']} {extras.get('forwarded_from_url') or ''}".strip())
    tv = extras.get("tv") or {}
    if tv:
        chans = ", ".join(f"{c.get('title') or c.get('slug')} ({c.get('airings')} marta)" for c in tv.get("channels") or [])
        lines.append(f"TV rolik: {tv.get('duration_sec')} s; efirga chiqishi: {tv.get('airings_count')} marta, "
                     f"{tv.get('channels_count')} kanalda: {chans}")
        times = [f"{a.get('start_local')} ({a.get('channel')})" for a in (tv.get("airings") or [])[:8]
                 if a.get("start_local")]
        if times:
            # rules that depend on the hour (energy drinks are banned on TV 07:00-22:00) read these
            lines.append("Efir vaqtlari (Toshkent vaqti): " + "; ".join(times))
        progs = []
        for a in tv.get("airings") or []:
            p = a.get("programme")
            if p and p not in progs:
                progs.append(p)
        if progs:
            lines.append("Efir paytidagi ko'rsatuvlar: " + "; ".join(progs[:6]))
    return "\n".join(lines)


def _stt_language(hint: str | None) -> str | None:
    if hint == "ru":
        return "ru"
    if hint in ("uz-latn", "uz-cyrl", "mixed"):
        return "uz"
    return None
