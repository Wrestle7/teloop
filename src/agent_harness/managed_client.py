"""同机托管客户端。普通 CLI 不加载服务依赖，写命令不因网络错误自动重放。"""
from __future__ import annotations

import argparse
from collections.abc import Iterator
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from httpx_sse import SSEError, connect_sse

from agent_harness.managed_args import read_closeout
from agent_harness.server.access import create_private_file, read_cli_key, read_private_file
from agent_harness.server.managed_store import ACTIVE
from agent_harness.tools.development import create_exclusive


class ClientError(RuntimeError):
    def __init__(self, detail: str, status: int | None = None, current: dict | None = None):
        super().__init__(detail)
        self.status, self.current = status, current


def local_origin(url: str) -> str:
    parsed = urlsplit(url)
    if (parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.path not in {"", "/"} or parsed.port == 0 or not url.isprintable()
            or not re.fullmatch(r"http://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?/?", url)):
        raise ClientError("仅允许本机回环 HTTP 地址，不接受账号、路径或查询参数")
    host = "[::1]" if parsed.hostname == "::1" else "127.0.0.1"
    return str(httpx.URL(f"http://{host}:{parsed.port or 80}"))


def _id(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,149}", value):
        raise ClientError("资源 ID 无效")
    return value


def _check(response: httpx.Response) -> None:
    if response.is_success:
        return
    # 错误页或重定向可能含请求上下文，只公开服务明确定义的冲突详情。
    current = None
    if response.headers.get("content-type", "").startswith("application/json"):
        response.read()
        fields = response.json()
        if isinstance(fields, dict) and isinstance(fields.get("current"), dict):
            current = fields["current"]
        if isinstance(fields, dict) and isinstance(fields.get("detail"), str):
            raise ClientError(fields["detail"], response.status_code, current)
    raise ClientError("服务拒绝请求，未跟随重定向", response.status_code)


def create_body(args: argparse.Namespace) -> dict:
    task = args.task_file.read_text(encoding="utf-8-sig") if args.task_file else args.task
    if not task.strip() or len(task) > 4000:
        raise ClientError("任务应为 1 到 4000 个字符")
    names = ("repo_alias", "mode", "provider", "model", "sandbox_mode", "max_steps", "max_requests",
             "max_cost_usd", "max_output_tokens", "enable_masking", "enable_plan", "enable_memory",
             "enable_lessons", "explore", "explore_evidence", "explore_team", "review_diff",
             "use_mcp", "mcp_servers", "pytest_scopes", "auto_approve_pytest", "allow_commands")
    body = {name: getattr(args, name) for name in names if getattr(args, name, None) is not None}
    scopes = body.get("pytest_scopes", [])
    if len(set(scopes)) != len(scopes):
        raise ClientError("自动授权范围不能重复")
    if "self_test" in scopes:
        # 与控制台及旧 API 的专用自测授权位一致，其他目的仍逐一核验。
        body["auto_approve_pytest"] = True
        body["pytest_scopes"] = [purpose for purpose in scopes if purpose != "self_test"]
    if args.allow_commands and (args.mode != "dev" or args.sandbox_mode == "local" or not body["auto_approve_pytest"]):
        raise ClientError("受控命令要求开发模式、Docker 和显式自测授权")
    if args.explore_team and (args.explore or args.explore_evidence):
        raise ClientError("双路探索与单助手互斥")
    if args.enable_memory is False and args.enable_lessons:
        raise ClientError("关闭记忆后不能启用经验")
    body["task"] = task
    closeout = read_closeout(args)
    if closeout.enabled:
        body["closeout"] = closeout.model_dump(mode="json")
    return body


class ManagedClient:
    def __init__(self, url: str, credential_path: Path):
        self.origin = local_origin(url)
        self.credential = credential_path.absolute()
        key = read_cli_key(self.credential)
        self.http = httpx.Client(base_url=self.origin + "/api/v2/", trust_env=False, follow_redirects=False,
                                 timeout=httpx.Timeout(45, connect=5),
                                 event_hooks={"request": [self._guard_origin]},
                                 headers={"Authorization": f"Bearer {key}"})

    def _guard_origin(self, request: httpx.Request) -> None:
        if not str(request.url).startswith(self.origin + "/api/v2/"):
            raise ClientError("禁止向本机托管接口以外的地址提交私有凭据")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.close()

    def read(self, path: str, **params):
        response = self.http.get(path, params=params)
        _check(response)
        return response.json()

    def send(self, path: str, body: dict, *, key: str | None = None) -> dict:
        headers = {}
        if key is not None:
            if not re.fullmatch("[a-zA-Z0-9_.-]{1,128}", key):
                raise ClientError("无效的幂等键")
            headers["Idempotency-Key"] = key
        response = self.http.post(path, json=body, headers=headers)
        _check(response)
        return response.json()

    def detail(self, run_id: str) -> dict:
        return self.read(f"runs/{_id(run_id)}")

    def page(self, run_id: str, after: int = 0, limit: int = 100) -> dict:
        result = self.read(f"runs/{_id(run_id)}/events/page", after=after, limit=limit)
        for expected, event in enumerate(result["events"], after + 1):
            if event["run_id"] != run_id or event["seq"] != expected:
                raise ClientError("分页事件与当前执行尝试或游标不一致")
        return result

    def watch(self, run_id: str, after: int = 0, limit: int | None = None) -> Iterator[dict]:
        """只重连 GET。已交给调用者的事件以本次尝试的连续序号为准。"""
        if after < 0 or (limit is not None and limit < 1):
            raise ClientError("起始序号不能为负，读取数量必须为正")
        path = f"runs/{_id(run_id)}/events"
        cursor, failures = after, 0
        while True:
            try:
                with connect_sse(self.http, "GET", path, headers={"Last-Event-ID": str(cursor)}) as source:
                    _check(source.response)
                    if source.response.headers.get("X-Run-Id") != run_id:
                        raise ClientError("订阅返回的尝试已改变")
                    for frame in source.iter_sse():
                        if frame.event == "reset":
                            raise ClientError("早期事件已清理，请用 status 重新载入", 410)
                        if frame.event == "session_expired":
                            raise ClientError("会话已过期", 401)
                        event = frame.json()
                        if event["run_id"] != run_id or frame.id != str(event["seq"]):
                            raise ClientError("事件归属或序号不一致")
                        if event["seq"] <= cursor:
                            continue
                        if event["seq"] != cursor + 1:
                            raise ClientError("事件序号不连续，请从上一个已确认序号补读")
                        cursor, failures = event["seq"], 0
                        yield event
                        if limit is not None and cursor - after >= limit:
                            return
                row = self.detail(run_id)
                if row["status"] not in ACTIVE and row["last_seq"] == cursor:
                    return
            except httpx.TransportError:
                # 流中断后继续订阅相同尝试，不对创建、审批或写回执行自动重试。
                if failures >= 3:
                    raise ClientError(f"连续断开，请使用同一运行 ID 和 --after {cursor} 继续订阅") from None
            failures += 1
            if failures > 3:
                raise ClientError(f"订阅无进展，请检查状态并从 --after {cursor} 补读")
            time.sleep(0.1 * 2 ** (failures - 1))

    def download(self, run_id: str, artifact_id: str, output: Path) -> dict:
        row = self.detail(run_id)
        artifact = next((item for item in row["artifacts"] if item["artifact_id"] == artifact_id), None)
        if not artifact:
            raise ClientError("当前尝试没有此登记产物", 404)
        response = self.http.get(f"runs/{_id(run_id)}/artifacts/{_id(artifact_id)}")
        _check(response)
        data = response.content
        if (sha256(data).hexdigest() != artifact["sha256"]
                or artifact.get("size") is not None and len(data) != artifact["size"]):
            raise ClientError("产物摘要或长度不符，未写入文件")
        create_exclusive(output, data)
        return {"run_id": run_id, "downloaded": True, **artifact}

    def _preview_file(self, preview_id: str) -> Path:
        if not re.fullmatch("[a-f0-9]{32}", preview_id):
            raise ClientError("预演编号无效")
        return self.credential.with_name(f".teloop-preview-{preview_id}")

    def preview(self, run_id: str, artifact_id: str) -> dict:
        result = self.send(f"runs/{_id(run_id)}/preview", {"artifact_id": _id(artifact_id)})
        token = result.pop("confirmation", None)
        if token:
            preview_id = uuid4().hex
            ticket = dict(origin=self.origin, run_id=run_id, artifact_id=artifact_id,
                          confirmation=token, expires_at=result["expires_at"])
            create_private_file(self._preview_file(preview_id), json.dumps(ticket).encode("utf8"))
            result["preview_id"] = preview_id
        return result

    def apply(self, run_id: str, artifact_id: str, preview_id: str, *, confirm: bool) -> dict:
        if confirm is not True:
            raise ClientError("写回需要显式确认")
        path = self._preview_file(preview_id)
        ticket = json.loads(read_private_file(path, max_size=2048))
        if (ticket["origin"], ticket["run_id"], ticket["artifact_id"]) != (self.origin, run_id, artifact_id):
            raise ClientError("预演与本次服务、运行或产物不匹配")
        try:
            if time.time() >= ticket["expires_at"]:
                raise ClientError("预演已过期，请重新预演")
            return self.send(f"runs/{_id(run_id)}/apply", {
                "artifact_id": _id(artifact_id), "confirmation": ticket["confirmation"], "confirm": True,
            })
        finally:
            path.unlink(missing_ok=True)

    def execute(self, args: argparse.Namespace):
        action = args.action
        if action == "pair":
            return self.send("pairing", {})
        if action == "capabilities":
            return self.read("capabilities", **({"probe_mcp": True} if args.probe_mcp else {}))
        if action == "lessons":
            return self.read("lessons")
        if action == "review-lesson":
            return self.send(f"lessons/{_id(args.lesson_id)}/review", {"action": args.decision, "version": args.version})
        if action == "list":
            return self.read("runs", limit=args.limit)
        if action == "create":
            return self.send("runs", create_body(args), key=args.key)
        run = _id(args.run_id)
        base = f"runs/{run}"
        if action == "status":
            return self.detail(run)
        if action == "propose":
            return self.send(base + "/lessons", {})
        if action == "events":
            return self.page(run, args.after, args.limit)
        if action == "download":
            return self.download(run, args.artifact_id, args.out)
        if action == "preview":
            return self.preview(run, args.artifact_id)
        if action == "apply":
            return self.apply(run, args.artifact_id, args.preview_id, confirm=args.confirm)
        version = {"state_version": args.state_version}
        if action in {"cancel", "resume", "finalize"}:
            return self.send(f"{base}/{action}", version, key=args.key if action == "resume" else None)
        if action == "decide":
            return self.send(f"{base}/approvals/{_id(args.approval_id)}/decision",
                             {**version, "generation": args.generation, "allow": args.allow})
        if action == "resolve":
            return self.send(f"{base}/operations/{_id(args.op_id)}/resolve",
                             {**version, "generation": args.generation, "action": args.decision})
        raise ClientError("不支持的操作")


def run_command(args: argparse.Namespace) -> int:
    try:
        with ManagedClient(args.url, args.credential_path) as client:
            if args.action == "watch":
                for event in client.watch(args.run_id, args.after, args.limit):
                    print(json.dumps(event, ensure_ascii=False), flush=True)
            else:
                print(json.dumps(client.execute(args), ensure_ascii=False, allow_nan=False))
        return 0
    except KeyboardInterrupt:
        print("已停止本地等待。服务端状态请用 status 核对。", file=sys.stderr)
        return 130
    except ClientError as exc:
        print(json.dumps({"detail": str(exc), "status": exc.status, "current": exc.current}, ensure_ascii=False),
              file=sys.stderr)
    except (httpx.HTTPError, SSEError):
        print("同机服务连接中断。请先查询状态，创建和续跑重试须沿用原幂等键。", file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError):
        print("请核对同机地址、私有凭据、JSON 清单、输出文件及预演编号。", file=sys.stderr)
    return 1
