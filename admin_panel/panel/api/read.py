"""Read-only JSON API. Same data and the same query parameters as the HTML pages."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from panel.data import compose, core, door1, files
from panel.data import funnel as funnel_data
from panel.data.activity import get_home_activity
from panel.data.db import DataUnavailable
from panel.data.knowledge import load_view
from panel.data.status import get_status
from panel.deps import item_filters, open_reader, page_number, settings_of, violation_filters
from panel.pages import extra
from panel.schemas import (
    ChannelsOut,
    DigestOut,
    EvalOut,
    EvidenceListOut,
    FunnelOut,
    HomeActivityOut,
    RegistriesOut,
    RegistryRowsOut,
    CostsOut,
    ItemDetail,
    ItemFilters,
    ItemPage,
    KnowledgeOut,
    RunsOut,
    SourceOut,
    StatusOut,
    ViolationFilters,
    ViolationPage,
)

router = APIRouter(prefix="/api", tags=["o'qish"])


@router.get("/status", response_model=StatusOut, summary="Jarayonlar holati, raqamlar va oxirgi voqealar")
def status(request: Request):
    return get_status(settings_of(request))


@router.get("/home-activity", response_model=HomeActivityOut, summary="TV va Telegramdagi faol tahlillar")
def home_activity(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return get_home_activity(settings_of(request))


@router.get("/channels", response_model=ChannelsOut, summary="Kanallar statistikasi bilan")
def channels(request: Request, q: str | None = None, sort: str = "id", dir: str = "asc"):
    with open_reader(request) as r:
        return compose.channels(r, q=q, sort=sort, desc=dir == "desc")


@router.get("/items", response_model=ItemPage, summary="Postlar lentasi (50 tadan, filtrlar bilan)")
def items(request: Request, f: ItemFilters = Depends(item_filters), page: int = Depends(page_number)):
    with open_reader(request) as r:
        return door1.items_page(r, f, page)


@router.get("/items/{item_id}", response_model=ItemDetail, summary="Post: asl ma'lumot, dalillar, barcha tahlillar")
def item(request: Request, item_id: str):
    view = load_view(settings_of(request).knowledge_dir)
    with open_reader(request) as r:
        detail = compose.item(r, item_id, view)
    if detail is None:
        raise HTTPException(status_code=404, detail="Post topilmadi")
    return detail


@router.get("/violations", response_model=ViolationPage, summary="Buzilish signallari (joriy tahlillar)")
def violations(request: Request, f: ViolationFilters = Depends(violation_filters),
               page: int = Depends(page_number)):
    view = load_view(settings_of(request).knowledge_dir)
    with open_reader(request) as r:
        if not r.core.available:
            return ViolationPage(core=r.core.info(), filters=f, rows=[], total=0, page=1, per_page=100, pages=1,
                                 stats=[])
        return core.violation_page(r, f, view, page)


@router.get("/runs", response_model=RunsOut, summary="Parser aylanishlari, kanal va yadro xatolari, video navbati")
def runs(request: Request):
    with open_reader(request) as r:
        return compose.runs(r)


@router.get("/costs", response_model=CostsOut, summary="Xarajat: kun, model va bosqich bo'yicha")
def costs(request: Request):
    with open_reader(request) as r:
        if not r.core.available:
            return CostsOut(core=r.core.info())
        return core.costs(r)


def _knowledge(request: Request) -> KnowledgeOut:
    view = load_view(settings_of(request).knowledge_dir)
    try:
        with open_reader(request) as r:
            return compose.knowledge(r, view)
    except DataUnavailable:
        return compose.knowledge(None, view)


@router.get("/rules", response_model=KnowledgeOut, summary="Qoidalar va manbalar")
def rules(request: Request):
    return _knowledge(request)


@router.get("/sources", response_model=list[SourceOut], summary="Manbalar (modda matnlari)")
def sources(request: Request):
    return list(load_view(settings_of(request).knowledge_dir).sources.values())


@router.get("/sources/{ref:path}", response_model=SourceOut, summary="Bitta manba")
def source(request: Request, ref: str):
    found = load_view(settings_of(request).knowledge_dir).sources.get(ref)
    if found is None:
        raise HTTPException(status_code=404, detail="Manba topilmadi")
    return found


# --- core v3 ------------------------------------------------------------------------------------


@router.get("/evidence", response_model=EvidenceListOut,
            summary="Dalil paketlari (evidence_index); faqat joriy qator yuklab olinadi: /evidence/{id}.zip")
def evidence(request: Request):
    return extra.evidence_list(request)


@router.get("/funnel", response_model=FunnelOut,
            summary="Kuzatuvga nomzod kanallar va kontaktlar xaritasi (suggest-channels bilan bir xil reyting)")
def funnel(request: Request):
    with open_reader(request) as r:
        return funnel_data.get(settings_of(request), r)


@router.get("/registries", response_model=RegistriesOut, summary="Litsenziya reyestrlari (knowledge/registries)")
def registries(request: Request):
    return files.registries(settings_of(request).knowledge_dir)


@router.get("/registries/{name}", response_model=RegistryRowsOut, summary="Reyestr yozuvlari (q bilan qidiruv)")
def registry(request: Request, name: str, q: str | None = None):
    found = files.registry_rows(settings_of(request).knowledge_dir, name, q)
    if found is None:
        raise HTTPException(status_code=404, detail="Reyestr topilmadi")
    return RegistryRowsOut(registry=found[0], q=q, rows=found[1][:500], total=len(found[1]))


@router.get("/eval", response_model=EvalOut, summary="Baholash partiyalari: yorliqlash jarayoni (model natijasisiz)")
def eval_batches(request: Request):
    return EvalOut(batches=files.eval_batches(settings_of(request).eval_dir))


@router.get("/digests", response_model=list[DigestOut], summary="Digest fayllari (core_data/digests)")
def digests(request: Request):
    return files.digests(settings_of(request).digests_dir)


@router.get("/reports", response_model=list[DigestOut], summary="Kanal hisobotlari (core_data/reports)")
def reports(request: Request):
    return files.reports(settings_of(request).reports_dir)
