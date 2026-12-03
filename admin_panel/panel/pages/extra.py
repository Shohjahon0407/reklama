"""Core v3 pages: evidence packages, funnel, registries, eval batches and digests (read-only)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response

from panel.data import evidence as evidence_data
from panel.data import files
from panel.data import funnel as funnel_data
from panel.data.door1 import channel_categories
from panel.deps import open_reader, settings_of
from panel.schemas import EvidenceListOut
from panel.web import render

router = APIRouter(include_in_schema=False)

# A digest's HTML is the core's own escaped rendering; it is still served as an isolated document:
# no scripts, no network, nothing from the panel's origin.
DIGEST_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox"


def evidence_list(request: Request) -> EvidenceListOut:
    s = settings_of(request)
    with open_reader(request) as r:
        return EvidenceListOut(core=r.core.info(), available=evidence_data.available(r),
                               rows=evidence_data.listing(r, s.core_data_dir))


@router.get("/evidence")
def evidence_page(request: Request):
    return render(request, "evidence.html", data=evidence_list(request))


@router.get("/evidence/{evidence_id:int}.zip")
def evidence_zip(request: Request, evidence_id: int):
    """The package zip of a current evidence_index row; only *.zip inside <core_data>/evidence/."""
    s = settings_of(request)
    with open_reader(request) as r:
        row = evidence_data.by_id(r, evidence_id, s.core_data_dir)
    path = evidence_data.safe_zip_path(s.core_data_dir, row.zip_path) if row is not None and row.current else None
    if path is None:
        raise HTTPException(status_code=404, detail="Dalil paketi topilmadi (yoki u eski, qayta qurilgan qator)")
    return FileResponse(path, media_type="application/zip", filename=path.name, headers={
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
        "Content-Security-Policy": "default-src 'none'; sandbox", "X-Evidence-Sha256": row.zip_sha256,
    }, content_disposition_type="attachment")


@router.get("/funnel")
def funnel_page(request: Request):
    s = settings_of(request)
    with open_reader(request) as r:
        data = funnel_data.get(s, r)
        categories = channel_categories(r)
    return render(request, "funnel.html", data=data, categories=categories)


@router.get("/registries")
def registries_page(request: Request):
    return render(request, "registries.html", data=files.registries(settings_of(request).knowledge_dir))


@router.get("/registries/{name}")
def registry_page(request: Request, name: str, q: str | None = None):
    found = files.registry_rows(settings_of(request).knowledge_dir, name, q)
    if found is None:
        return render(request, "error.html", status_code=404, message=f"Reyestr topilmadi: {name}")
    registry, rows = found
    return render(request, "registry.html", registry=registry, rows=rows[:500], total=len(rows), q=q or "")


@router.get("/eval")
def eval_page(request: Request):
    return render(request, "eval.html", batches=files.eval_batches(settings_of(request).eval_dir),
                  eval_dir=settings_of(request).eval_dir)


@router.get("/eval/{name}/report")
def eval_report_page(request: Request, name: str):
    eval_dir = settings_of(request).eval_dir
    text = files.eval_report(eval_dir, name)
    if text is None:
        return render(request, "error.html", status_code=404, message=f"Hisobot topilmadi: {name}")
    return render(request, "eval_report.html", batch=files.eval_batch(eval_dir, name), text=text)


@router.get("/digests")
def digests_page(request: Request):
    s = settings_of(request)
    return render(request, "digests.html", digests=files.digests(s.digests_dir), reports=files.reports(s.reports_dir))


@router.get("/reports/{name}")
def report_file(request: Request, name: str):
    text = files.report_text(settings_of(request).reports_dir, name)
    if text is None:
        return render(request, "error.html", status_code=404, message=f"Hisobot topilmadi: {name}")
    return render(request, "digest.html", digest_name=name, text=text, back="/digests")


@router.get("/digests/{name}")
def digest_file(request: Request, name: str):
    path = files.digest_file(settings_of(request).digests_dir, name)
    if path is None:
        return render(request, "error.html", status_code=404, message=f"Digest topilmadi: {name}")
    if path.suffix == ".html":
        return Response(path.read_bytes()[:files.MAX_TEXT_BYTES], media_type="text/html; charset=utf-8", headers={
            "Content-Security-Policy": DIGEST_CSP, "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer"})
    text = path.read_bytes()[:files.MAX_TEXT_BYTES].decode("utf-8", errors="replace")
    return render(request, "digest.html", digest_name=name, text=text)
