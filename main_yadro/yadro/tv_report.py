"""`tv-report`: TV ad breaks, spots and the hourly ad share of one broadcast day (no model call, free).

Reads door2.db read-only (blocks, airings, creatives, hour_load, programmes) and the core's analyses of the
spots. Article 27 of the advertising law is applied only as a signal: an hour recorded in full whose ad share
is above the limit is "tekshiruv kerak", never a verdict. The measured share counts every second between
black+silence cuts that the door classed as an ad break, so channel promos and programme announcements
(which article 27 exempts) can be inside it.

The limits are taken from the fetched lex.uz text (knowledge/sources/reklama_qonuni/modda_027.yaml). If that
text no longer contains the expected wording, no limit is applied and the report says so.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select, text

from main_yadro.readers import door2
from main_yadro.readers.door1 import _engine, _json, _utc
from yadro.db.models import Analysis, Violation

# Uzbekistan has no daylight saving time; the door uses the same offset (tv_door settings timezone_offset_sec).
LOCAL_TZ = timezone(timedelta(hours=5))
ART27_REF = "reklama_qonuni/modda_027"
_HOUR_RX = re.compile(r"bir soati davomida yigirma foiz", re.IGNORECASE)
# "koʻrsatuv" / "oʻn": the lex.uz apostrophe (U+02BB) counts as a letter for \w, so any one character.
_DAY_RX = re.compile(r"bir sutkada ko.?rsatuv vaqtining o.?n besh foiz", re.IGNORECASE)
FULL_HOUR_SLACK_SEC = 60  # an hour counts as recorded in full when at most this much of it is missing
NEAR_LIMIT_PP = 1.0  # percentage points: block edges are only accurate to a second or two


@dataclass
class Art27:
    hour_pct: float | None
    day_pct: float | None
    quote: str | None
    url: str | None
    verified: bool
    problem: str | None = None


@dataclass
class TvReport:
    day: date
    generated_at: datetime
    markdown: str
    hours_flagged: list[dict] = field(default_factory=list)
    counts: dict = field(default_factory=dict)


def art27_limits(knowledge) -> Art27:
    src = knowledge.sources.get(ART27_REF) if knowledge else None
    if src is None or src.is_todo:
        return Art27(None, None, None, None, False, "27-modda matni yuklanmagan (`python -m yadro sources fetch`)")
    body = src.text.strip()
    first = body.split("\n", 1)[0].strip()
    hour = 20.0 if _HOUR_RX.search(body) else None
    day = 15.0 if _DAY_RX.search(body) else None
    problem = None
    if hour is None or day is None:
        problem = "27-modda matnida kutilgan 'yigirma foiz' / 'oʻn besh foiz' so'zlari topilmadi; chegara qo'llanmadi"
    return Art27(hour, day, first, src.url, bool(src.verified), problem)


def _local(dt: datetime | None) -> datetime | None:
    return dt.astimezone(LOCAL_TZ) if dt else None


def _hms(dt: datetime | None) -> str:
    return _local(dt).strftime("%H:%M:%S") if dt else "-"


def _day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=LOCAL_TZ).astimezone(timezone.utc)
    return start, start + timedelta(days=1)


def _naive(dt: datetime) -> str:
    """door2 stores naive UTC; compare as text in the same format SQLAlchemy writes."""
    return dt.astimezone(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")


def latest_day(conn) -> date | None:
    v = conn.execute(text("SELECT MAX(start_at) FROM blocks")).scalar() or \
        conn.execute(text("SELECT MAX(start_at) FROM captures")).scalar()
    return _local(_utc(v)).date() if v else None


def _load_door(conn, day: date) -> dict:
    lo, hi = _day_bounds(day)
    p = {"lo": _naive(lo), "hi": _naive(hi)}
    q = lambda sql: [dict(r) for r in conn.execute(text(sql), p).mappings().all()]  # noqa: E731
    sources = {r["id"]: r for r in q("SELECT id, username, title, external_id FROM sources")}
    captures = q("""SELECT c.id, c.source_id, c.start_at, c.end_at, c.status, c.mode, c.duration_sec,
                           c.raw_deleted_at, c.path, w.kind FROM captures c LEFT JOIN ad_windows w ON w.id = c.window_id
                    WHERE c.start_at >= :lo AND c.start_at < :hi ORDER BY c.start_at""")
    blocks = q("""SELECT id, capture_id, source_id, start_at, end_at, pieces, repeated_pieces, method, clip_path
                  FROM blocks WHERE start_at >= :lo AND start_at < :hi ORDER BY source_id, start_at""")
    airings = q("""SELECT id, creative_id, source_id, block_id, start_at, end_at, ber, programme_before,
                          programme_after FROM airings WHERE start_at >= :lo AND start_at < :hi ORDER BY start_at""")
    hours = q("""SELECT source_id, hour_start, ad_seconds, covered_seconds, pct, blocks, method FROM hour_load
                 WHERE hour_start >= :lo AND hour_start < :hi ORDER BY source_id, hour_start""")
    programmes = q("""SELECT source_id, title, start_at, end_at, duration_sec FROM programmes
                      WHERE end_at > :lo AND start_at < :hi ORDER BY source_id, start_at""")
    ids = sorted({a["creative_id"] for a in airings})
    creatives = {}
    if ids:
        marks = ",".join(str(int(i)) for i in ids)
        for r in conn.execute(text(f"""
                SELECT c.id, c.duration_sec, c.airings_count, c.channels_count, c.seen_once, c.clip_path,
                       c.thumb_path, c.first_aired_at, c.last_aired_at, c.item_id, i.analysis_status, i.raw_meta
                FROM creatives c LEFT JOIN items i ON i.id = c.item_id WHERE c.id IN ({marks})""")).mappings():
            creatives[r["id"]] = dict(r)
    for rows, keys in ((captures, ("start_at", "end_at", "raw_deleted_at")), (blocks, ("start_at", "end_at")),
                       (airings, ("start_at", "end_at")), (hours, ("hour_start",)),
                       (programmes, ("start_at", "end_at")), (list(creatives.values()),
                                                              ("first_aired_at", "last_aired_at"))):
        for r in rows:
            for k in keys:
                r[k] = _utc(r[k])
    for c in creatives.values():
        c["raw_meta"] = _json(c["raw_meta"])
    return {"sources": sources, "captures": captures, "blocks": blocks, "airings": airings, "hours": hours,
            "programmes": programmes, "creatives": creatives}


def _analyses(Session, item_ids: list[str]) -> dict[str, dict]:
    if not item_ids:
        return {}
    out: dict[str, dict] = {}
    with Session() as s:
        rows = s.scalars(select(Analysis).where(Analysis.item_id.in_(item_ids), Analysis.gate == "tv",
                                                Analysis.status == "done")
                         .order_by(Analysis.finished_at.desc(), Analysis.id.desc())).all()
        for a in rows:
            if a.item_id in out:
                continue
            viols = s.scalars(select(Violation).where(Violation.analysis_id == a.id)).all()
            out[a.item_id] = {
                "id": a.id, "is_ad": a.is_ad, "confidence": a.ad_confidence, "advertiser": a.advertiser_guess,
                "categories": a.categories or [], "risk": a.risk_level, "summary": a.summary_uz,
                "text": a.combined_text or "", "candidates": list(a.candidate_rules or []),
                "gaps": list(a.media_gaps or []), "cost": a.cost_usd or 0.0,
                "violations": [{"rule": v.rule_id, "severity": v.severity, "verified": v.verified_evidence,
                                "quote": (v.evidence_quote or "")[:300], "where": v.matched_source or v.evidence_source,
                                "explanation": v.explanation, "confidence": v.confidence,
                                "refs": list(v.source_refs or [])} for v in viols],
            }
    return out


def _programme_at(progs: list[dict], source_id: int, t: datetime) -> dict | None:
    for p in progs:
        if p["source_id"] == source_id and p["start_at"] <= t < p["end_at"]:
            return p
    return None


BREAK_GAP_SEC = 5.0  # blocks at most this far apart are one ad break


def ad_breaks(blocks: list[dict]) -> list[dict]:
    """Blocks of one channel -> ad breaks: duplicates (overlapping recordings) dropped, neighbours joined."""
    out: list[dict] = []
    for b in sorted(blocks, key=lambda x: (x["start_at"], x["end_at"])):
        if out and (b["start_at"] - out[-1]["end_at"]).total_seconds() <= BREAK_GAP_SEC:
            cur = out[-1]
            if b["end_at"] > cur["end_at"]:
                cur["end_at"] = b["end_at"]
            if not any(x["start_at"] == b["start_at"] and x["end_at"] == b["end_at"] for x in cur["blocks"]):
                cur["blocks"].append(b)
            continue
        out.append({"start_at": b["start_at"], "end_at": b["end_at"], "blocks": [b]})
    return out


def _hour_status(h: dict, law: Art27) -> tuple[str, bool]:
    if h["covered_seconds"] < 3600 - FULL_HOUR_SLACK_SEC:
        return f"qisman yozilgan ({h['covered_seconds'] / 60:.0f} daq), baholanmaydi", False
    if law.hour_pct is None:
        return "chegara qo'llanmadi", False
    if h["pct"] > law.hour_pct:
        return f"**tekshiruv kerak** ({law.hour_pct:g}% dan yuqori)", True
    if h["pct"] > law.hour_pct - NEAR_LIMIT_PP:
        return f"chegaraga yaqin ({law.hour_pct:g}%), qo'lda tekshirish tavsiya", False
    return f"{law.hour_pct:g}% dan past", False


def _spot_label(c: dict, an: dict | None) -> str:
    if an and an.get("advertiser"):
        return f"#{c['id']} {an['advertiser']}"
    return f"#{c['id']}"


def build(app, day: date | None = None) -> TvReport | None:
    kw = app.settings.door_kwargs("tv")
    if not door2.exists(**kw):
        return None
    _, url = door2._url(kw["data_dir"], kw["database_url"])
    with _engine(url).connect() as conn:
        day = day or latest_day(conn)
        if day is None:
            return None
        d = _load_door(conn, day)
    law = art27_limits(app.knowledge)
    item_ids = [c["item_id"] for c in d["creatives"].values() if c["item_id"]]
    an = _analyses(app.Session, item_ids)
    now = datetime.now(timezone.utc)
    src = d["sources"]
    name = lambda sid: (src.get(sid) or {}).get("title") or (src.get(sid) or {}).get("username") or str(sid)  # noqa: E731

    L: list[str] = [f"# TV reklama hisoboti — {day:%Y-%m-%d}", "",
                    f"Yaratildi: {_local(now):%Y-%m-%d %H:%M} (Toshkent). Manba: itv.uz arxivi, door2.db. "
                    "Model chaqirilmadi; tahlil natijalari yadroning mavjud tahlillaridan olingan.", ""]

    caps = d["captures"]
    chans = sorted({c["source_id"] for c in caps} | {b["source_id"] for b in d["blocks"]}, key=name)
    by_kind = defaultdict(lambda: [0, 0.0])
    for c in caps:
        k = c["kind"] or ("live" if c["mode"] == "live" else "-")
        by_kind[k][0] += 1
        by_kind[k][1] += (c["duration_sec"] or 0) / 60
    kept_raw = [c for c in caps if c["path"] and not c["raw_deleted_at"]]
    L += ["## Qamrov", "",
          f"- Kanallar: {', '.join(name(s) for s in chans) or '-'}",
          f"- Yozilgan oynalar: {len(caps)} ("
          + ", ".join(f"{k}: {n} ta, {m:.0f} daq" for k, (n, m) in sorted(by_kind.items())) + ")",
          f"- Holat: " + ", ".join(f"{s} {n}" for s, n in sorted(_count(c["status"] for c in caps).items())),
          f"- Xom yozuvlar: {len(caps) - len(kept_raw)} tasi o'chirilgan, {len(kept_raw)} tasi hali turibdi "
          "(reklama bloklari va roliklar kesib olingach o'chiriladi)",
          "- Kun to'liq yozilmagan: faqat EPG ko'rsatuv chegaralari atrofidagi oynalar (±4 daq), qo'lda "
          "berilgan tanaffuslar va to'liq soat(lar). Oynalardan tashqaridagi reklama bu hisobotda yo'q.", ""]

    # Article 27
    L += ["## 27-modda: reklamaning efir vaqtidagi ulushi", ""]
    if law.quote:
        L += [f"> {law.quote}", f">", f"> — O‘RQ-776, 27-modda, 1-qism ([lex.uz]({law.url}))"
              + ("" if law.verified else "; matn avtomatik olingan, inson hali tasdiqlamagan (`verified: false`)"), ""]
    if law.problem:
        L += [f"**Diqqat:** {law.problem}", ""]
    flagged = []
    if d["hours"]:
        L += ["| Kanal | Soat | Reklama | Yozilgan | Ulush | Bloklar | Holat |", "|---|---|---|---|---|---|---|"]
        for h in d["hours"]:
            st, flag = _hour_status(h, law)
            hs = _local(h["hour_start"])
            L.append(f"| {name(h['source_id'])} | {hs:%H:%M}–{(hs + timedelta(hours=1)):%H:%M} | "
                     f"{h['ad_seconds']:.0f} s ({h['ad_seconds'] / 60:.1f} daq) | {h['covered_seconds'] / 60:.0f} daq | "
                     f"{h['pct']:.1f}% | {h['blocks']} | {st} |")
            if flag:
                flagged.append({"channel": name(h["source_id"]), "hour": f"{hs:%H:%M}", "pct": round(h["pct"], 1)})
        L.append("")
    else:
        L += ["To'liq soat o'lchovi yo'q (`config/ad_windows.yaml` da `kind: full_hour` oyna yozilmagan yoki "
              "hali qayta ishlanmagan).", ""]
    if law.day_pct is not None:
        L += [f"Sutkalik {law.day_pct:g}% chegara: butun sutka yozilmagani uchun o'lchanmadi.", ""]
    L += ["Bu hukm emas. O'lchov qora kadr + jimlik chegaralari orasidagi reklama bloklarini sanaydi; kanalning o'z "
          "ko'rsatuvlari haqidagi anons va logotip (27-modda bo'yicha istisno) ham blok ichida bo'lishi mumkin. "
          "Chegaradan oshgan soat blok kliplari bilan qo'lda ko'rib chiqiladi.", ""]

    # Timeline: blocks one cut apart are one ad break; the same block seen by two overlapping recordings once
    air_by_block = defaultdict(list)
    for a in d["airings"]:
        air_by_block[a["block_id"]].append(a)
    L += ["## Vaqt chizig'i: reklama tanaffuslari", ""]
    if not d["blocks"]:
        L += ["Blok topilmadi.", ""]
    for sid in chans:
        breaks = ad_breaks([b for b in d["blocks"] if b["source_id"] == sid])
        if not breaks:
            continue
        total = sum((br["end_at"] - br["start_at"]).total_seconds() for br in breaks)
        L += [f"### {name(sid)} — {len(breaks)} ta tanaffus, jami {total / 60:.1f} daq", "",
              "| Boshlanish | Tugash | Davom. | Ko'rsatuv | Roliklar (tartib bilan) | Klip(lar) |", "|---|---|---|---|---|---|"]
        for br in breaks:
            p = _programme_at(d["programmes"], sid, br["start_at"])
            seen, spots = set(), []
            for b in br["blocks"]:
                for a in air_by_block.get(b["id"], []):
                    c = d["creatives"].get(a["creative_id"])
                    if c and c["id"] not in seen:
                        seen.add(c["id"])
                        spots.append(_spot_label(c, an.get(c["item_id"] or "")))
            dur = (br["end_at"] - br["start_at"]).total_seconds()
            clips = ", ".join(f"`{b['clip_path']}`" for b in br["blocks"] if b["clip_path"])
            L.append(f"| {_hms(br['start_at'])} | {_hms(br['end_at'])} | {dur / 60:.1f} daq | "
                     f"{(p or {}).get('title') or '-'} | {', '.join(spots) or '-'} | {clips or '-'} |")
        L.append("")

    # Spots
    per_day = defaultdict(lambda: defaultdict(int))
    for a in d["airings"]:
        per_day[a["creative_id"]][a["source_id"]] += 1
    L += ["## Roliklar", "",
          "Har bir noyob rolik yadroda bir marta tahlil qilinadi. \"Jami\" — door2 bazasidagi barcha kunlar bo'yicha.", "",
          "| Rolik | Davom. | Shu kuni | Jami | Reklama beruvchi | Toifalar | Xavf | Buzilishlar | Tahlil |",
          "|---|---|---|---|---|---|---|---|---|"]
    order = sorted(d["creatives"].values(), key=lambda c: (-sum(per_day[c["id"]].values()), c["id"]))
    for c in order:
        a = an.get(c["item_id"] or "")
        today = "; ".join(f"{name(s)} {n}" for s, n in per_day[c["id"]].items())
        total = f"{c['channels_count']} kanalda {c['airings_count']} marta"
        if c["seen_once"]:
            total += " (takror topilmagan)"
        viols = ", ".join(f"{v['rule']} ({v['severity']}{'' if v['verified'] else ', dalil tasdiqlanmagan'})"
                          for v in (a or {}).get("violations", [])) or ("yo'q" if a else "-")
        status = f"tahlil #{a['id']}" if a else (c["analysis_status"] or "item yo'q")
        L.append(f"| #{c['id']} | {c['duration_sec']:.0f} s | {today} | {total} | "
                 f"{(a or {}).get('advertiser') or '-'} | {', '.join((a or {}).get('categories') or []) or '-'} | "
                 f"{(a or {}).get('risk') or '-'} | {viols} | {status} |")
    L.append("")
    detailed = [c for c in order if an.get(c["item_id"] or "")]
    if detailed:
        L += _conclusions(detailed, an, app.knowledge, d["airings"], name)
    pending = sum(1 for c in order if not an.get(c["item_id"] or ""))
    if pending:
        L += [f"{pending} ta rolik hali tahlil qilinmagan: `python -m yadro run-once --gate tv --max-cost <USD>`.", ""]

    counts = {"captures": len(caps), "blocks": len(d["blocks"]), "airings": len(d["airings"]),
              "creatives": len(d["creatives"]), "analysed": len(detailed), "hours": len(d["hours"]),
              "hours_flagged": len(flagged)}
    return TvReport(day, now, "\n".join(L).rstrip() + "\n", flagged, counts)


def _where(src: str | None) -> str:
    s = (src or "").lower()
    if "audio" in s:
        return "ovozda"
    if "frame" in s or "visual" in s or "image" in s:
        return "kadrda"
    return src or "materialda"


def _law(knowledge, ref: str) -> str:
    src = (knowledge.sources.get(ref) if knowledge else None)
    if src is None:
        return ref
    return f"{src.document.split('(')[0].strip()}, {src.article}-modda" + (f" ({src.title})" if src.title else "")


def _conclusions(detailed: list[dict], an: dict, knowledge, airings: list[dict], name) -> list[str]:
    """Per analysed spot: what it advertises, the verdict signals with their evidence and the law."""
    ads = [c for c in detailed if an[c["item_id"]]["is_ad"]]
    flagged = [c for c in detailed if an[c["item_id"]]["violations"]]
    risk = _count(an[c["item_id"]]["risk"] or "none" for c in detailed)
    L = ["## Xulosa", "",
         f"- Tahlil qilingan noyob roliklar: {len(detailed)}; reklama deb topilgani: {len(ads)}; "
         f"qonun buzilishi signali bor: {len(flagged)}",
         "- Xavf darajasi: " + ", ".join(f"{k} {v}" for k, v in sorted(risk.items())),
         f"- Tahlil narxi: ${sum(an[c['item_id']]['cost'] for c in detailed):.4f}", ""]
    if flagged:
        L += ["| Rolik | Reklama beruvchi | Qoida | Daraja | Dalil | Qonun |", "|---|---|---|---|---|---|"]
        for c in flagged:
            a = an[c["item_id"]]
            for v in a["violations"]:
                laws = "; ".join(_law(knowledge, r) for r in v["refs"]) or "-"
                quote = v["quote"].replace("|", "/").replace("\n", " ")[:140]
                L.append(f"| #{c['id']} | {a['advertiser'] or '-'} | {v['rule']} | {v['severity']} | "
                         f"\"{quote}\" ({_where(v['where'])}{'' if v['verified'] else ', tasdiqlanmagan'}) | {laws} |")
        L.append("")
    L += ["### Har bir rolik bo'yicha", ""]
    times = defaultdict(list)
    for x in airings:
        times[x["creative_id"]].append(x)
    for c in detailed:
        a = an[c["item_id"]]
        rules = {r.id: r for r in knowledge.active_rules()} if knowledge else {}
        aired = ", ".join(f"{_hms(x['start_at'])} ({name(x['source_id'])})" for x in times[c["id"]][:8])
        L.append(f"#### Rolik #{c['id']} — {a['advertiser'] or 'reklama beruvchi aniqlanmadi'}")
        L.append("")
        L.append(f"- Davomiyligi {c['duration_sec']:.0f} s; efirda: {aired or '-'}; jami {c['channels_count']} "
                 f"kanalda {c['airings_count']} marta; klip `{c['clip_path'] or '-'}`")
        conf = f" (ishonch {a['confidence']:.2f})" if a["confidence"] is not None else ""
        L.append(f"- Reklama: {'ha' if a['is_ad'] else 'yo‘q'}{conf}; toifa: {', '.join(a['categories']) or '-'}; "
                 f"xavf: {a['risk'] or '-'}")
        if a["summary"]:
            L.append(f"- Xulosa: {a['summary']}")
        if a["violations"]:
            for v in a["violations"]:
                title = rules[v["rule"]].title if v["rule"] in rules else ""
                L.append(f"- **{v['rule']}** {title} [{v['severity']}]: dalil {_where(v['where'])} — \"{v['quote']}\""
                         + ("" if v["verified"] else " (iqtibos materialda topilmadi, qo'lda tekshiring)"))
                if v["explanation"]:
                    L.append(f"  - Asos: {v['explanation']}")
                if v["refs"]:
                    L.append(f"  - Qonun: {'; '.join(_law(knowledge, r) for r in v['refs'])}")
        else:
            checked = ", ".join(a["candidates"]) or "nomzod qoida yo'q"
            L.append(f"- Buzilish topilmadi (tekshirilgan qoidalar: {checked})")
        if a["gaps"]:
            L.append("- Tahlil qilinmagan qism: " + "; ".join(f"{g.get('part') or g.get('type')}: {g.get('reason')}"
                                                             for g in a["gaps"]))
        if a["text"].strip():
            excerpt = " ".join(a["text"].split())[:500]
            L.append(f"- Material (ovoz matni va kadrlardagi yozuv): {excerpt}{'…' if len(a['text']) > 500 else ''}")
        L.append("")
    return L


def _count(values) -> dict:
    out: dict = defaultdict(int)
    for v in values:
        out[v] += 1
    return out
