"""v1 的流拥有执行任务。显式登记的 v2 仓库由服务托管，断开订阅不会取消任务。"""

from __future__ import annotations

import asyncio
import json
from math import isfinite
import re
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent_harness import __version__
from agent_harness.config import AgentConfig, LLMProvider, SandboxMode
from agent_harness.evals import load_benchmark_tasks
from agent_harness.loop import LLMClient
from agent_harness.runtime import RunSpec, open_run
from agent_harness.runtime.budget import ModelRequestPool, RequestUncertain
from agent_harness.sandbox import DockerAvailability, check_docker_available
from agent_harness.sandbox.patch import private_storage_path
from agent_harness.schemas import StopReason, TraceEvent
from agent_harness.server.access import LocalAccess, LocalGuard
from agent_harness.server.artifacts import Artifacts
from agent_harness.server.managed_store import StoreError
from agent_harness.server.service import ManagedRunService
from agent_harness.server.storage import RunRecord, SQLiteRunStore, utc_now_iso
from agent_harness.server.v2 import build_router

if TYPE_CHECKING:
    from agent_harness.tools.mcp_catalog import MCPServer


LLMFactory = Callable[[AgentConfig], LLMClient]
SandboxHook = Callable[[Path], None]
DockerChecker = Callable[[str], DockerAvailability]
WEB_MAX_STEPS = 50


def _docker_detail(status: DockerAvailability) -> str:
    """公开启动条件，避免把 Docker 的原始错误和宿主路径带出服务。"""
    if not status.cli_installed:
        return "未安装 Docker CLI"
    if not status.daemon_running:
        return "Docker 守护进程未启动或连接失败"
    return "可用" if status.image_ready else "指定的沙盒镜像不可用"


class RunStreamRequest(BaseModel):
    """POST /api/v1/runs/stream 请求体强类型契约。"""

    model_config = ConfigDict(extra="forbid")

    repo_path: str = Field(min_length=1, max_length=500, description="目标仓库路径（须落在服务白名单目录内）")
    task: str = Field(min_length=1, max_length=4_000, description="任务指令")
    provider: LLMProvider | None = Field(default=None, description="选择服务支持的模型提供方")
    sandbox_mode: SandboxMode | None = Field(default=None, description="可选沙盒模式（local / docker）")
    max_steps: int | None = Field(default=None, ge=1, le=WEB_MAX_STEPS, description="可选最大步数上限")
    enable_masking: bool | None = Field(default=None, description="是否开启旧输出折叠")
    enable_plan: bool | None = Field(default=None, description="是否启用 update_plan 工具")
    enable_memory: bool | None = Field(default=None, description="是否加载轻量 Memory")
    use_mcp: bool = Field(default=False, description="是否通过 stdio MCP Server 提供只读工具")


def build_web_spec(
    req: RunStreamRequest, *, config: AgentConfig, repo_dir: Path, run_id: str,
) -> RunSpec:
    """只传递 v1 允许覆盖的选项，保留原始服务配置供统一执行器校验。"""
    if req.max_steps is not None and req.max_steps > WEB_MAX_STEPS:
        raise ValueError("max_steps 超过 v1 服务上限")
    overrides = {
        "provider": req.provider,
        "sandbox_mode": req.sandbox_mode,
        "max_steps": req.max_steps if req.max_steps is not None else min(config.max_steps, WEB_MAX_STEPS),
        "enable_observation_masking": req.enable_masking,
        "enable_plan_tool": req.enable_plan,
        "enable_memory": req.enable_memory,
    }
    return RunSpec.create(
        source="web", config=config, repo=repo_dir, task=req.task, run_id=run_id,
        use_mcp=req.use_mcp, auto_approve_pytest=True,
        overrides={k: v for k, v in overrides.items() if v is not None},
    )


def _format_sse(event: str, data: dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


def resolve_allowed_repo(repo_path: str, allowed_roots: tuple[Path, ...]) -> Path:
    """严格解析并校验请求仓库路径是否落在白名单根目录之内，杜绝任意目录读取/克隆风险。"""
    raw = Path(repo_path)
    candidate = raw if raw.is_absolute() else (Path.cwd() / raw)
    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise HTTPException(status_code=400, detail="非法仓库路径") from exc

    if not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise HTTPException(
            status_code=403,
            detail="禁止访问白名单目录之外的仓库",
        )
    if not resolved.exists() or not resolved.is_dir():
        raise HTTPException(
            status_code=404,
            detail="目标仓库目录不存在",
        )
    return resolved


def create_app(
    *,
    base_config: AgentConfig | None = None,
    allowed_repo_roots: Sequence[str | Path] = (Path("benchmarks"),),
    db_path: str | Path = Path("runs/server_runs.db"),
    max_concurrent_runs: int = 4,
    request_pool: ModelRequestPool | None = None,
    poll_interval_sec: float = 0.2,
    heartbeat_interval_sec: float = 15.0,
    llm_factory: LLMFactory | None = None,
    on_sandbox_created: SandboxHook | None = None,
    docker_checker: DockerChecker | None = None,
    registered_repos: Mapping[str, str | Path] | None = None,
    allowed_models: Mapping[str, Sequence[str]] | None = None,
    mcp_servers: tuple[MCPServer, ...] = (),
    managed_root: str | Path | None = None,
    credential_path: str | Path | None = None,
    chat_workspace: Path | None = None,
    chat_home: Path | None = None,
    approval_timeout_sec: float = 300,
    pairing_ttl_sec: float = 120,
    session_ttl_sec: float = 43200,
    preview_ttl_sec: float = 120,
) -> FastAPI:
    """构造可测试、可注入依赖的 FastAPI + SSE 服务应用。"""
    resolved_roots = tuple(Path(r).resolve() for r in allowed_repo_roots)
    store = SQLiteRunStore(db_path)
    max_slots = max(1, max_concurrent_runs)
    requests = request_pool or ModelRequestPool()
    access = managed = artifacts = None
    if registered_repos is not None or managed_root is not None or credential_path is not None:
        if any(not isfinite(n) or n <= 0 for n in (pairing_ttl_sec, session_ttl_sec, preview_ttl_sec,
                                                   poll_interval_sec, heartbeat_interval_sec)):
            raise ValueError("本机服务时限与订阅间隔必须为正数")
        repos = {}
        root = Path(managed_root or store.db_path.parent / "managed").resolve()
        token = Path(credential_path or store.db_path.parent / ".private" / "cli.token").absolute()
        for name, path in (registered_repos or {}).items():
            if not re.fullmatch(r"[\w-][\w.-]{0,99}", name):
                raise ValueError("仓库别名仅支持文字、数字、短横线、下划线及非首位的点")
            repo = Path(path).resolve()
            for private in (root, token, store.db_path):
                if not private_storage_path(private.resolve(), repo):
                    raise ValueError("请将服务私有材料存放在登记仓库之外或受排除的私有目录中")
            repos[name] = repo
        access = LocalAccess(store, token, pairing_ttl_sec=pairing_ttl_sec, session_ttl_sec=session_ttl_sec)
        managed = ManagedRunService(
            store, base_config=base_config or AgentConfig.from_env(), repos=repos, root=root, max_active=max_slots,
            allowed_models=allowed_models, mcp_servers=mcp_servers,
            request_pool=requests, llm_factory=llm_factory, on_sandbox_created=on_sandbox_created,
            approval_timeout_sec=approval_timeout_sec,
        )
        artifacts = Artifacts(managed, store, preview_ttl_sec=preview_ttl_sec)
    active_tasks: dict[str, asyncio.Task[Any]] = {}
    slot_lock = asyncio.Lock()
    effective_docker_checker: DockerChecker = docker_checker or (
        lambda img: check_docker_available(img, timeout_sec=2.0)
    )
    docker_cache: dict[str, Any] = {"ts": 0.0, "result": None}

    async def _get_docker_status(image: str, *, force_refresh: bool = False) -> DockerAvailability:
        now = time.monotonic()
        cached = docker_cache["result"]
        if (
            not force_refresh
            and cached is not None
            and cached.image == image
            and (now - docker_cache["ts"]) < 5.0
        ):
            return cached
        avail = await asyncio.to_thread(effective_docker_checker, image)
        docker_cache["ts"] = now
        docker_cache["result"] = avail
        return avail

    @asynccontextmanager
    async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
        await store.init()
        if managed:
            await access.start()
            await artifacts.start()
            await managed.start()
        try:
            if managed and app.state.launch:
                await app.state.launch()
            yield
        finally:
            if managed:
                await stop_chat()
                await managed.shutdown()
            # 服务优雅退出时取消所有在途 Agent 任务，避免残留子进程与临时目录
            for task_obj in list(active_tasks.values()):
                if not task_obj.done():
                    task_obj.cancel()
            if active_tasks:
                await asyncio.gather(*active_tasks.values(), return_exceptions=True)
            active_tasks.clear()

    app = FastAPI(
        title="teloop API",
        version=__version__,
        lifespan=_lifespan,
    )
    app.state.run_store = store
    app.state.active_tasks = active_tasks
    app.state.access = access
    app.state.managed_service = managed
    app.state.launch = None
    app.add_middleware(LocalGuard, access=access)
    if managed:
        from agent_harness.conversation import Conversations
        from agent_harness.server.chat import install_chat

        if chat_workspace is None:
            # 嵌入式服务未指定对话目录时，只使用其已登记目录和独立的本机记录。
            chat_workspace = next(iter(managed.repos.values()), store.db_path.parent)
            chat_home = chat_home or store.db_path.parent / ".private" / "chat"
        chat = Conversations(managed.base_config, chat_workspace, chat_home)
        stop_chat = install_chat(app, chat)
        app.include_router(build_router(
            managed, access, artifacts, docker_status=_get_docker_status, poll_interval_sec=poll_interval_sec,
            heartbeat_interval_sec=heartbeat_interval_sec,
        ))

    @app.exception_handler(RequestValidationError)
    async def invalid_input(_: Request, exc: RequestValidationError) -> JSONResponse:
        # 请求体可含配对码、写回凭据和用户输入。返回字段位置，禁止回显原始值。
        fields = [e["loc"][:2] for e in exc.errors() if e.get("type") != "extra_forbidden"]
        return JSONResponse({"detail": "请求参数无效或含未允许的字段", "fields": fields}, status_code=422)

    @app.exception_handler(StoreError)
    async def store_error(_: Request, exc: StoreError) -> JSONResponse:
        return JSONResponse({"detail": exc.detail, "current": exc.current}, status_code=exc.status_code)

    def _has_benchmarks(root: Path) -> bool:
        return root.is_dir() and any(root.glob("task_*/task.json"))

    @app.get("/api/v1/benchmarks")
    def list_benchmarks() -> list[dict[str, Any]]:
        project_root = Path.cwd().resolve()
        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for root in resolved_roots:
            if not _has_benchmarks(root):
                continue
            for task in load_benchmark_tasks(root):
                if task.task_id in seen_ids:
                    continue
                if managed and task.repo_path.resolve() not in managed.repos.values():
                    continue
                seen_ids.add(task.task_id)
                resolved_repo = task.repo_path.resolve()
                if managed:
                    repo_rel = next(k for k, v in managed.repos.items() if v == resolved_repo)
                else:
                    try:
                        repo_rel = resolved_repo.relative_to(project_root).as_posix()
                    except ValueError:
                        repo_rel = resolved_repo.as_posix()
                items.append(
                    {
                        **task.model_dump(mode="json", exclude={"repo_path"}),
                        "repo_path": repo_rel,
                    }
                )
        return items

    @app.get("/health")
    async def health() -> dict[str, Any]:
        default_cfg = managed.base_config if managed else base_config or AgentConfig.from_env()
        docker_status = await _get_docker_status(default_cfg.docker_image)
        # 仅公开运行选项和题库是否存在，不返回各服务的配置、地址或密钥状态。
        benchmarks_present = await asyncio.to_thread(any, map(_has_benchmarks, resolved_roots))
        docker_required = default_cfg.sandbox_mode == SandboxMode.DOCKER
        return {
            "status": "ok",
            "managed_enabled": managed is not None,
            "version": __version__,
            "default_provider": default_cfg.provider.value,
            "default_sandbox_mode": default_cfg.sandbox_mode.value,
            "capabilities": {
                "providers": [provider.value for provider in default_cfg.profiles],
                "sandbox_modes": [SandboxMode.DOCKER.value] if docker_required else [mode.value for mode in SandboxMode],
                "max_steps": min(default_cfg.max_steps, WEB_MAX_STEPS),
                "benchmarks_present": benchmarks_present,
            },
            "docker_available": docker_status.ready,
            "docker_detail": _docker_detail(docker_status),
            "active_runs": len(active_tasks),
            "max_concurrent_runs": max_slots,
            "allowed_repo_roots": [] if managed else [r.name for r in resolved_roots],
        }

    def public_record(record: RunRecord) -> RunRecord:
        return record.model_copy(update={
            "repo_path": Path(record.repo_path).name,
            "trace_path": Path(record.trace_path).name if record.trace_path else None,
            "error": "任务未正常结束，请在本机核对记录" if record.error else None,
        })

    @app.get("/api/v1/runs", response_model=list[RunRecord])
    async def list_runs(limit: int = Query(default=20, ge=1, le=100)) -> list[RunRecord]:
        await store.init()
        return [public_record(r) for r in await store.list_runs(limit=limit)]

    @app.get("/api/v1/runs/{run_id}", response_model=RunRecord)
    async def get_run(run_id: str) -> RunRecord:
        await store.init()
        rec = await store.get_run(run_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="未找到运行记录")
        return public_record(rec)

    @app.post("/api/v1/runs/stream")
    async def stream_run(req: RunStreamRequest, request: Request) -> StreamingResponse:
        target = managed.repos.get(req.repo_path, req.repo_path) if managed else req.repo_path
        repo_dir = resolve_allowed_repo(str(target), resolved_roots)
        if managed and repo_dir not in managed.repos.values():
            raise HTTPException(status_code=403, detail="仓库未登记")
        run_id = f"srv-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid4().hex[:6]}"
        try:
            config = managed.base_config if managed else base_config or AgentConfig.from_env()
        except ValueError as exc:
            raise HTTPException(status_code=500, detail="服务配置无效，请检查启动环境。") from exc
        try:
            spec = build_web_spec(req, config=config, repo_dir=repo_dir, run_id=run_id)
        except ValidationError as exc:
            # 避免向 HTTP 客户端回显 Pydantic 的原始配置输入。
            raise HTTPException(status_code=400, detail="服务运行配置无效，请检查提供方和资源限制。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        cfg = spec.config

        if cfg.sandbox_mode == SandboxMode.DOCKER:
            docker_status = await _get_docker_status(cfg.docker_image, force_refresh=True)
            if not docker_status.ready:
                raise HTTPException(
                    status_code=400,
                    detail=f"Docker 沙盒不可用，{_docker_detail(docker_status)}",
                )

        if llm_factory is None and not cfg.has_api_key:
            raise HTTPException(
                status_code=400,
                detail=f"provider={cfg.provider.value} 尚未配置有效 API Key。",
            )

        await store.init()

        queue: asyncio.Queue[tuple[str, str, dict[str, Any]]] = asyncio.Queue(maxsize=512)

        def _enqueue(kind: str, event_name: str, payload: dict[str, Any]) -> None:
            try:
                queue.put_nowait((kind, event_name, payload))
            except asyncio.QueueFull:
                # 队列满时丢弃最旧的非终态事件，确保终态事件永不阻塞
                try:
                    queue.get_nowait()
                    queue.put_nowait((kind, event_name, payload))
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass

        def _on_trace_event(ev: TraceEvent) -> None:
            _enqueue("event", ev.event_type, ev.model_dump(mode="json"))

        async def _run_agent_job() -> None:
            try:
                async with open_run(
                    spec, llm_factory=llm_factory, on_event=_on_trace_event,
                    on_sandbox_created=on_sandbox_created, request_pool=requests,
                ) as session:
                    outcome = await session.run()
                    summary = outcome.summary
                    if summary is None:
                        raise RuntimeError("运行结束后没有生成摘要")

                final_status = "completed" if summary.stop_reason == StopReason.COMPLETED else "failed"
                unknown = summary.stop_reason == StopReason.ERROR and summary.budget.unknown_requests
                await store.finish_run(
                    run_id,
                    status=final_status,
                    stop_reason="request_unknown" if unknown else summary.stop_reason.value,
                    steps_used=summary.budget.steps_used,
                    total_tokens=summary.budget.total_tokens,
                    cost_usd=summary.budget.total_cost_usd,
                    trace_path=summary.trace_path,
                    final_answer=summary.final_answer,
                )
                final = summary.model_dump(mode="json")
                if summary.trace_path:
                    final["trace_path"] = Path(summary.trace_path).name
                _enqueue("done", "run_summary", final)
            except asyncio.CancelledError:
                # 保护持久化收尾不被二次取消打断，同时沙盒已由 with 上下文自动清理完毕
                await asyncio.shield(
                    store.finish_run(
                        run_id,
                        status="cancelled",
                        stop_reason="client_disconnected",
                        error="客户端断连或服务端取消，已回收沙盒与子进程资源。",
                    )
                )
                raise
            except Exception as exc:  # noqa: BLE001
                failure = exc if isinstance(exc, RequestUncertain) else exc.__cause__
                if isinstance(failure, RequestUncertain):
                    budget = failure.budget
                    await store.finish_run(
                        run_id, status="failed", stop_reason="request_unknown", error=str(failure),
                        steps_used=budget.steps_used, total_tokens=budget.total_tokens, cost_usd=budget.total_cost_usd,
                    )
                    _enqueue("error", "error", {
                        "run_id": run_id, "error_type": "request_unknown", "message": str(failure),
                        "request_id": failure.request_id, "budget": budget.model_dump(mode="json"),
                    })
                    return
                err_msg = f"{type(exc).__name__}: {exc}"
                await store.finish_run(
                    run_id,
                    status="failed",
                    stop_reason="error",
                    error=err_msg,
                )
                _enqueue("error", "error", {
                    "run_id": run_id, "error_type": type(exc).__name__, "message": "任务执行失败，请查看运行记录。",
                })
            finally:
                # 同步释放并发槽位（无 await），杜绝 Starlette/anyio CancelScope 二次取消导致槽位永久泄漏
                active_tasks.pop(run_id, None)

        # 同一临界区登记 SQLite 与实际任务，建表或插入失败时不留下占位槽。
        async with slot_lock:
            if len(active_tasks) >= max_slots:
                raise HTTPException(
                    status_code=429,
                    detail=f"当前并发运行数已达上限（{max_slots}），请稍后重试。",
                )
            await store.create_run(
                RunRecord(
                    run_id=run_id, status="running", provider=cfg.provider.value, model=cfg.model,
                    repo_path=str(repo_dir), task=req.task, created_at=utc_now_iso(),
                )
            )
            agent_task = asyncio.create_task(_run_agent_job(), name=f"agent-{run_id}")
            active_tasks[run_id] = agent_task

        async def _sse_generator() -> AsyncIterator[str]:
            last_emit = time.monotonic()
            try:
                yield _format_sse("stream_opened", {"run_id": run_id, "repo": repo_dir.name})
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        kind, ev_name, payload = await asyncio.wait_for(
                            queue.get(),
                            timeout=poll_interval_sec,
                        )
                    except asyncio.TimeoutError:
                        if await request.is_disconnected():
                            break
                        if agent_task.done() and queue.empty():
                            break
                        now = time.monotonic()
                        if now - last_emit >= heartbeat_interval_sec:
                            last_emit = now
                            yield ": keep-alive\n\n"
                        continue

                    last_emit = time.monotonic()
                    yield _format_sse(ev_name, payload)
                    if kind in {"done", "error"}:
                        break
            finally:
                # 无论正常结束、客户端断连还是 Starlette/anyio 取消，均确保取消后台任务并同步释放槽位
                try:
                    if not agent_task.done():
                        agent_task.cancel()
                    await asyncio.shield(asyncio.gather(agent_task, return_exceptions=True))
                except asyncio.CancelledError:
                    pass
                finally:
                    active_tasks.pop(run_id, None)

        return StreamingResponse(
            _sse_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-Run-Id": run_id,
            },
        )

    return app
