from __future__ import annotations

from bizatlas.auth.rbac import Action, Principal
from bizatlas.contracts.models import Envelope
from bizatlas.data import repo
from bizatlas.ingest.upload import ingest_metrics_file
from bizatlas.kg.graph import build_guarantee_graph
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile

from apps.api.app.schemas import CompanyEventRequest, CreateCompanyRequest, SyncMetricsRequest
from apps.api.app.upload_guard import validate_upload
from apps.api.auth_deps import guard

router = APIRouter()

@router.get("/v1/companies")
def companies(principal: Principal = Depends(guard(Action.ANALYZE))) -> Envelope[list[dict]]:
    return Envelope(ok=True, data=repo.list_companies())

@router.post("/v1/companies")
def create_company(
    req: CreateCompanyRequest,
    principal: Principal = Depends(guard(Action.MANAGE_COMPANIES)),
) -> Envelope[dict]:
    created = repo.create_company(req.name, req.industry, stock_code=req.stock_code)
    return Envelope(ok=True, data=created)

@router.get("/v1/companies/{company_id}")
def get_company(
    company_id: str, principal: Principal = Depends(guard(Action.ANALYZE))
) -> Envelope[dict]:
    company = repo.get_company(company_id)
    if not company:
        raise HTTPException(status_code=404, detail="company not found")
    metrics = repo.load_metrics(company_id)
    return Envelope(
        ok=True,
        data={**company, "metrics_count": len(metrics), "metrics": [m.model_dump(mode="json") for m in metrics]},
    )

@router.post("/v1/companies/{company_id}/sync-metrics")
def sync_company_metrics(
    company_id: str,
    req: SyncMetricsRequest | None = None,
    principal: Principal = Depends(guard(Action.DATA_WRITE)),
) -> Envelope[dict]:
    """从实时数据源（东财 F10 公开财报）同步财务指标。

    与手工录入并存：实时源覆盖的指标更新，拿不到的指标保留原值并在
    `unavailable` 里说明原因——不把「没取到」伪装成「没有风险」。
    """
    from bizatlas.data.live_sync import LiveDataDisabled, sync_company_metrics

    try:
        data = sync_company_metrics(company_id, stock_code=(req.stock_code if req else "") or None)
    except LiveDataDisabled as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Envelope(ok=True, data=data)


@router.get("/v1/companies/{company_id}/events")
def get_company_events(
    company_id: str, principal: Principal = Depends(guard(Action.ANALYZE))
) -> Envelope[dict]:
    if not repo.get_company(company_id):
        raise HTTPException(status_code=404, detail="company not found")
    return Envelope(ok=True, data=repo.load_events(company_id))


@router.post("/v1/companies/{company_id}/events")
def upsert_company_event(
    company_id: str,
    req: CompanyEventRequest,
    principal: Principal = Depends(guard(Action.DATA_WRITE)),
) -> Envelope[dict]:
    if not repo.get_company(company_id):
        raise HTTPException(status_code=404, detail="company not found")
    repo.save_event(
        company_id,
        req.event,
        value=req.value,
        source=req.source,
        as_of=req.as_of,
    )
    return Envelope(ok=True, data=repo.load_events(company_id))


@router.post("/v1/companies/{company_id}/documents")
async def upload_document(
    company_id: str,
    file: UploadFile = File(...),
    request: Request = None,
    principal: Principal = Depends(guard(Action.DATA_WRITE)),
) -> Envelope[dict]:
    if not repo.get_company(company_id):
        raise HTTPException(status_code=404, detail="company not found")
    content = await validate_upload(file, request)
    try:
        result = ingest_metrics_file(company_id, file.filename or "metrics.csv", content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Envelope(ok=True, data=result, meta={"degraded": False})

@router.get("/v1/companies/{company_id}/graph")
def company_graph(
    company_id: str,
    fixture_id: str | None = None,
    principal: Principal = Depends(guard(Action.ANALYZE)),
) -> Envelope[dict]:
    fid = fixture_id
    if company_id in {"healthy", "risky", "defaulted"}:
        fid = company_id
    data = build_guarantee_graph(company_id, fixture_id=fid)
    return Envelope(ok=True, data=data)
