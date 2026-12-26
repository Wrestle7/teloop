"""托管任务的同机 HTTP 契约。命令与订阅分离，订阅端只消费已提交事件。"""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, StrictInt

from agent_harness.closeout import CloseoutConfig
from agent_harness.config import AgentConfig, LLMProvider, SandboxMode
from agent_harness.runtime.budget import BudgetExceeded, BudgetLedger
from agent_harness.schemas import BudgetState
from agent_harness.server.access import COOKIE, LocalAccess
from agent_harness.server.artifacts import Artifacts
from agent_harness.server.managed_store import ACTIVE, StoreError
from agent_harness.server.service import ManagedRunService
from agent_harness.tools.permissions import PYTEST_SCOPES


def _collaboration(config: AgentConfig, *, configured: bool, sandbox_ready: bool) -> dict:
    """预算是派发前的必要条件。真实的工具、差异、自测、授权仍由运行中的节点判定。"""
    ledger = BudgetLedger(config, BudgetState())
    modes = {}
    for flag, node in (("explore", "explorer"), ("explore_team", "explore_a"), ("review_diff", "review")):
        reason = None
        if not configured:
            reason = "model_unavailable"
        elif not sandbox_ready:
            reason = "sandbox_unavailable"
        else:
            try:
                ledger.assistant_admission(node)
            except BudgetExceeded as exc:
                reason = exc.reason
        modes[flag] = {"enabled": getattr(config, flag), "available": reason is None, "reason": reason}
    modes["explore_evidence"] = {**modes["explore"], "enabled": config.explore_evidence}
    available = any(mode["available"] for mode in modes.values())
    return {"available": available, "reason": None if available else modes["review_diff"]["reason"], **modes}


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Pair(Input):
    code: SecretStr = Field(min_length=1, max_length=128)


class Create(Input):
    repo_alias: str = Field(min_length=1, max_length=100)
    task: str = Field(min_length=1, max_length=4000)
    mode: Literal["eval", "dev"] = "eval"
    provider: LLMProvider | None = None
    sandbox_mode: SandboxMode | None = None
    max_steps: StrictInt | None = Field(None, ge=1, le=200)
    max_requests: StrictInt | None = Field(None, ge=1, le=10000)
    max_cost_usd: float | None = Field(None, gt=0, allow_inf_nan=False)
    max_output_tokens: StrictInt | None = Field(None, ge=1)
    enable_masking: StrictBool | None = None
    enable_plan: StrictBool | None = None
    enable_memory: StrictBool | None = None
    explore: StrictBool | None = None
    explore_evidence: StrictBool | None = None
    explore_team: StrictBool | None = None
    review_diff: StrictBool | None = None
    use_mcp: StrictBool = False
    auto_approve_pytest: StrictBool = False
    allow_commands: StrictBool = False
    pytest_scopes: list[str] = Field(default_factory=list, max_length=len(PYTEST_SCOPES))
    closeout: CloseoutConfig | None = None


class Version(Input):
    state_version: StrictInt = Field(ge=1)


class Decision(Version):
    generation: StrictInt = Field(ge=1)
    allow: StrictBool


class Resolution(Version):
    generation: StrictInt = Field(ge=1)
    action: Literal["retry", "terminate", "discard"]


class Preview(Input):
    artifact_id: str = Field(min_length=1, max_length=128)


class Apply(Preview):
    confirmation: SecretStr = Field(min_length=1, max_length=128)
    confirm: StrictBool


_KEY = r"^[a-zA-Z0-9_.-]{1,128}$"
_MAX_SEQ = (1 << 63) - 1


def _offset(request: Request, after: int | None) -> int:
    values = request.headers.getlist("last-event-id")
    if not values:
        return after or 0
    if len(values) != 1 or not re.fullmatch(r"[0-9]{1,19}", values[0]) or int(values[0]) > _MAX_SEQ:
        raise HTTPException(422, "事件游标无效")
    # EventSource 自动重连会保留原 URL。浏览器已确认的事件优先于初次订阅的 after。
    return int(values[0])


def _event(event: dict) -> str:
    kind = event["event_type"]
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", kind):
        kind = "message"
    body = json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return f"id: {event['seq']}\nevent: {kind}\ndata: {body}\n\n"


def build_router(service: ManagedRunService, access: LocalAccess, artifacts: Artifacts, *,
                 docker_status, poll_interval_sec: float, heartbeat_interval_sec: float) -> APIRouter:
    api = APIRouter(prefix="/api/v2")
    store = service.store

    @api.post("/pairing")
    async def pairing(request: Request):
        if request.state.actor.kind != "cli":
            raise HTTPException(403, "仅允许本机 CLI 发起配对")
        return {"code": await access.issue_pairing(), "expires_in": access.pairing_ttl}

    @api.post("/session")
    async def session(request: Request, body: Pair, response: Response):
        token = await access.exchange(body.code.get_secret_value(), request.state.origin)
        response.set_cookie(COOKIE, token, path="/api", max_age=max(1, int(access.session_ttl)),
                            secure=request.scope["scheme"] == "https", httponly=True, samesite="strict")
        return {"authenticated": True}

    @api.delete("/session")
    async def logout(request: Request, response: Response):
        if request.state.actor.kind != "session":
            raise HTTPException(403, "当前没有浏览器会话")
        await access.logout(request.state.actor)
        response.delete_cookie(COOKIE, path="/api")
        return {"authenticated": False}

    @api.get("/capabilities")
    async def capabilities():
        cfg = service.base_config
        docker = await docker_status(cfg.docker_image)
        providers = []
        sandbox_ready = cfg.sandbox_mode != SandboxMode.DOCKER or docker.ready
        for name, profile in cfg.profiles.items():
            available = profile.has_api_key or service.llm_factory is not None
            providers.append({"provider": name.value, "model": profile.model, "available": available,
                              "collaboration": _collaboration(cfg.with_provider(name), configured=available,
                                                              sandbox_ready=sandbox_ready)})
        return {
            "repositories": [{"repo_alias": name, "available": path.is_dir() and path.resolve() == path}
                             for name, path in service.repos.items()],
            "providers": providers, "default_provider": cfg.provider.value,
            "sandbox_modes": ["docker"] if cfg.sandbox_mode == SandboxMode.DOCKER else ["local", "docker"],
            "default_sandbox_mode": cfg.sandbox_mode.value,
            "limits": {"max_steps": cfg.max_steps, "max_requests": cfg.request_limit,
                       "max_cost_usd": cfg.max_cost_usd, "max_output_tokens": cfg.max_output_tokens,
                       "max_active": service.max_active, "approval_timeout_sec": service.approval_timeout_sec},
            "docker": {"available": docker.ready, "reason": None if docker.ready else "容器引擎或指定镜像不可用"},
            "mcp": {"available": True, "read_only": True},
            "memory": {"available": True, "enabled": cfg.enable_memory},
            "collaboration": next(p["collaboration"] for p in providers if p["provider"] == cfg.provider.value),
            "pytest_scopes": sorted(PYTEST_SCOPES),
        }

    @api.get("/runs")
    async def listing(request: Request, limit: int = Query(20, ge=1, le=100)):
        return await store.list_managed(request.state.actor.owner_id, limit=limit)

    @api.get("/runs/{run_id}")
    async def detail(request: Request, run_id: str):
        return await store.detail(request.state.actor.owner_id, run_id)

    @api.post("/runs", status_code=202)
    async def create(request: Request, body: Create, key: Annotated[str, Header(alias="Idempotency-Key", pattern=_KEY)]):
        if len(set(body.pytest_scopes)) != len(body.pytest_scopes):
            raise HTTPException(422, "自动授权范围不能重复")
        row = await service.create(request.state.actor.owner_id, body.model_dump(mode="json", exclude_none=True), key=key)
        return {**await detail(request, row["run_id"]), "replayed": bool(row.get("replayed"))}

    @api.post("/runs/{run_id}/cancel")
    async def cancel(request: Request, run_id: str, body: Version):
        await service.cancel(request.state.actor.owner_id, run_id, state_version=body.state_version)
        return await detail(request, run_id)

    @api.post("/runs/{run_id}/resume", status_code=202)
    async def resume(request: Request, run_id: str, body: Version,
                     key: str | None = Header(None, alias="Idempotency-Key", pattern=_KEY)):
        row = await service.resume(request.state.actor.owner_id, run_id, state_version=body.state_version, key=key)
        return {**await detail(request, row["run_id"]), "replayed": bool(row.get("replayed"))}

    @api.post("/runs/{run_id}/approvals/{approval_id}/decision")
    async def decide(request: Request, run_id: str, approval_id: str, body: Decision):
        await service.decide(request.state.actor.owner_id, run_id, approval_id, **body.model_dump())
        return await detail(request, run_id)

    @api.post("/runs/{run_id}/operations/{op_id}/resolve")
    async def resolve(request: Request, run_id: str, op_id: str, body: Resolution):
        await service.resolve(request.state.actor.owner_id, run_id, op_id, **body.model_dump())
        return await detail(request, run_id)

    @api.post("/runs/{run_id}/finalize")
    async def finalize(request: Request, run_id: str, body: Version):
        await artifacts.finalize(request.state.actor.owner_id, run_id, body.state_version)
        return await detail(request, run_id)

    @api.get("/runs/{run_id}/artifacts/{artifact_id}")
    async def download(request: Request, run_id: str, artifact_id: str):
        name, data = await artifacts.download(request.state.actor.owner_id, run_id, artifact_id)
        return Response(data, media_type="application/json" if name.endswith(".json") else "text/x-diff",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @api.post("/runs/{run_id}/preview")
    async def preview(request: Request, run_id: str, body: Preview):
        return await artifacts.review(request.state.actor, run_id, body.artifact_id)

    @api.post("/runs/{run_id}/apply")
    async def apply(request: Request, run_id: str, body: Apply):
        if not body.confirm:
            raise HTTPException(422, "写回需要明确确认")
        return await artifacts.review(request.state.actor, run_id, body.artifact_id,
                                      confirmation=body.confirmation.get_secret_value())

    @api.get("/runs/{run_id}/events")
    async def events(request: Request, run_id: str, after: int | None = Query(None, ge=0, le=_MAX_SEQ)):
        owner = request.state.actor.owner_id
        cursor = _offset(request, after)
        row = await store.get_attempt(owner, run_id)
        if cursor > row["last_seq"]:
            raise HTTPException(409, "事件游标超过当前进度")
        page = await store.events(owner, run_id, after=cursor)

        async def stream():
            nonlocal cursor, page
            heartbeat = time.monotonic() + heartbeat_interval_sec
            while not await request.is_disconnected():
                for event in page:
                    if event["seq"] <= cursor:
                        continue
                    if event["seq"] != cursor + 1:
                        yield "event: reset\ndata: {}\n\n"
                        return
                    cursor = event["seq"]
                    yield _event(event)
                if not page:
                    current = await store.get_attempt(owner, run_id)
                    if current["status"] not in ACTIVE and current["last_seq"] <= cursor:
                        return
                    await asyncio.sleep(poll_interval_sec)
                if time.monotonic() >= heartbeat:
                    try:
                        await access.authenticate(request, request.state.origin)
                    except HTTPException:
                        yield "event: session_expired\ndata: {}\n\n"
                        return
                    # 注释只占一行。额外空行会让部分客户端重复派发上一个 ID 的空事件。
                    yield ": keep-alive\n"
                    heartbeat = time.monotonic() + heartbeat_interval_sec
                try:
                    page = await store.events(owner, run_id, after=cursor)
                except StoreError as exc:
                    if exc.status_code != 410:
                        raise
                    yield "event: reset\ndata: {}\n\n"
                    return

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no", "X-Run-Id": run_id})

    return api
