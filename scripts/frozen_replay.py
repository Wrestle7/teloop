"""在冻结基线上应用净补丁。三个独立工作副本只共享只读的候选定义。"""
from __future__ import annotations

import ast
import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from agent_harness.closeout import CloseoutState, Requirement
from agent_harness.evals.runner import BenchmarkTask
from agent_harness.loop.verifier import dependency_failure
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.candidate import Candidate, freeze_candidate, is_test_rel_path, tree_hashes
from agent_harness.sandbox.patch import candidate_id, freeze_delivery, manifest_digest, read_patch, reconcile_patch
from scripts import blind_suite, frozen_suite
from scripts.blind_checks import HIDDEN, IMAGE, REGRESSION, SCOPES, TARGET
from scripts.closeout_suite import FROZEN, bind_instances
from scripts.study_report import require


EMPTY = manifest_digest({})
MAX_REPORT = 4_000_000


def digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def legacy_holdout(data: bytes) -> str:
    """只用于核对 public-v2 登记的同一份隐藏检查，运行身份另按原始字节计算。"""
    return manifest_digest({"test_hidden.py": frozen_suite.text_digest(data)})


@dataclass(frozen=True)
class Checklist:
    nodes: dict[str, list[str]]
    items: tuple[Requirement, ...]
    hidden_digest: str
    prompt_sha256: str
    baseline_digest: str | None

    @property
    def mapping_digest(self) -> str:
        return manifest_digest({r.id: r.model_dump(mode="json") for r in self.items})


def checklist(task_id: str) -> Checklist:
    """从发布的检查集重建实例。当前候选的实际收集结果不得反过来定义分母。"""
    number = task_id[-2:]
    if task_id in blind_suite.TASKS:
        archive = json.loads(blind_suite.text(blind_suite.FROZEN))
        require(manifest_digest(archive) == blind_suite.FROZEN_DIGEST, "盲测原件摘要错误")
        row = archive["tasks"][task_id]
        case = blind_suite.read_case(number)
        blind_suite.verify_record(case, row)
        nodes = row["instances"]
        items = bind_instances(case["requirements"], nodes["requirements"])
        return Checklist(nodes, items, row["hidden_digest"], digest(case["prompt"].encode()),
                         row["original"]["baseline_digest"])

    row = json.loads(FROZEN.read_bytes())["tasks"].get(task_id)
    require(row is not None, "未知的冻结任务")
    items = bind_instances(frozen_suite.mapping_for(number), row["instances"])
    hidden = (frozen_suite.DATA / "checks" / number / "test_hidden.py").read_bytes()
    names = sorted(HIDDEN + "::" + f.name for f in ast.parse(hidden).body
                   if isinstance(f, ast.FunctionDef) and f.name.startswith("test_"))
    require(len(names) == 1, "旧题的终审实例数量已变")
    nodes = dict(public=sorted([TARGET, REGRESSION]), requirements=row["instances"], hidden=names)
    return Checklist(nodes, items, legacy_holdout(hidden), row["prompt_sha256"], None)


def identity(task: BenchmarkTask, checks: Checklist) -> dict:
    root = task.repo_path
    visible = tree_hashes(root, source=True)
    baseline = manifest_digest(visible)
    files = tree_hashes(root / "hidden_tests")
    hidden = manifest_digest(files)
    require(task.requirements == checks.items and digest(task.prompt.encode()) == checks.prompt_sha256,
            "题面或必验检查映射漂移")
    if checks.baseline_digest:
        require(hidden == checks.hidden_digest, "终审原件漂移")
        require(baseline == checks.baseline_digest, "基线与冻结盲测不符")
    else:
        # public-v2 的登记源码允许跨 checkout 改变换行。交给运行器和回执的始终是实测字节摘要。
        data = (root / HIDDEN).read_bytes()
        require(files == {"test_hidden.py": digest(data)} and legacy_holdout(data) == checks.hidden_digest,
                "终审原件漂移")
        number = task.task_id[-2:]
        row = json.loads(FROZEN.read_bytes())["tasks"][task.task_id]
        require(frozen_suite.check_hashes(number, folder=root) == row["checks"], "诊断套件检查漂移")
    return dict(task_id=task.task_id, baseline_digest=baseline, hidden_digest=hidden,
                tests_digest=manifest_digest({k: v for k, v in visible.items() if is_test_rel_path(k)}),
                mapping_digest=checks.mapping_digest,
                environment_digest=manifest_digest({"mode": "docker", "image": IMAGE}))


def patch_identity(patch: Path | None, baseline: str) -> dict:
    if patch is None:
        return dict(changes_digest=EMPTY, candidate_digest=candidate_id(baseline, EMPTY),
                    patch_sha256=None, manifest_sha256=None, nonempty=False, delivery_id=None)
    sidecar = Path(str(patch) + ".json")
    require(all(p.resolve() == p.absolute() for p in (patch, sidecar)), "补丁路径被重定向")
    data, meta = read_patch(patch)
    require(data and meta.get("baseline_digest") == baseline, "清单缺少可信基线或与本题不一致")
    require(not any(is_test_rel_path(name) or name.lower().startswith("requirements_public/")
                    for name in meta["files"]), "补丁试图修改检查集")
    return dict(changes_digest=meta["changes_digest"], candidate_digest=meta["candidate_digest"],
                patch_sha256=digest(data), manifest_sha256=digest(sidecar.read_bytes()),
                nonempty=True, delivery_id=meta.get("delivery_id"))


def _apply(box: SandboxWorkspace, patch: Path | None, binding: dict) -> Candidate:
    box.freeze_baseline()
    require(manifest_digest(dict(box.baseline.files)) == binding["baseline_digest"], "复制时基线漂移")
    if patch is not None:
        expected = binding["candidate_digest"]
        review = reconcile_patch(box.root, patch, expected_candidate_digest=expected)
        require(review.status == "before" and not review.written and
                tree_hashes(box.root) == box.baseline.files, "预演改变了基线")
        applied = reconcile_patch(box.root, patch, expected_candidate_digest=expected, write=True)
        require(applied.written and applied.status == "before" and applied.paths == review.paths,
                "交付没有完整应用到干净副本")
        for name in applied.paths:
            source = box.baseline.root / name
            box.changes[name] = (source.read_bytes() if name in box.baseline.files else None,
                                 (box.root / name).read_bytes())
    candidate = freeze_candidate(box)
    require(not candidate.test_changes and candidate.digest == binding["candidate_digest"] and
            all(getattr(candidate, key) == binding[key] for key in (
                "baseline_digest", "tests_digest", "changes_digest", "environment_digest")),
            "实际应用的候选、检查或环境与冻结数据不符")
    return candidate


def _result(case) -> str:
    failure = case.find("failure")
    if case.find("error") is not None:
        return "runtime_error"
    if case.find("skipped") is not None:
        return "skipped"
    if failure is None:
        return "passed"
    message = failure.get("message", "")
    path = case.get("file", "").replace("\\", "/")
    if (message.startswith(("assert ", "AssertionError", "Failed: DID NOT RAISE"))
            and path + ":" in (failure.text or "").replace("\\", "/")):
        return "assertion"
    return "runtime_error"


def junit_results(data: bytes, expected: list[str], exit_code: int, prefix: str) -> dict[str, str]:
    """按完整实例和同一次验收的 JUnit 前缀核对。业务异常和测试断言单列。"""
    def failure(reason: str) -> dict[str, str]:
        return dict.fromkeys(expected, reason)

    try:
        root = ElementTree.fromstring(data)
    except (ParseError, DefusedXmlException, LookupError, ValueError):
        return failure("invalid_report")
    if root.tag != "testsuites" or len(root) != 1 or root[0].tag != "testsuite":
        return failure("invalid_report")
    suite = root[0]
    results = {}
    for case in suite.iter("testcase"):
        if not case.get("classname", "").startswith(prefix + "."):
            return failure("report_mismatch")
        name = case.get("file", "").replace("\\", "/") + "::" + case.get("name", "")
        if name not in expected:
            return failure("unexpected_instance")
        if name in results:
            return failure("duplicate_instance")
        if sum(c.tag in {"failure", "error", "skipped"} for c in case) > 1:
            return failure("invalid_report")
        results[name] = _result(case)
    if set(results) != set(expected):
        return failure("missing_instance")
    counts = {k: len(list(suite.iter(tag))) for k, tag in (
        ("tests", "testcase"), ("failures", "failure"), ("errors", "error"), ("skipped", "skipped"))}
    if any(suite.get(k) != str(v) for k, v in counts.items()):
        return failure("invalid_report")
    if exit_code != int(bool(counts["failures"] or counts["errors"])):
        return failure("exit_mismatch")
    return results


def _prefix(binding: dict, scope: str) -> str:
    return manifest_digest(dict(binding=binding, scope=scope))


def _read_report(path: Path) -> bytes | None:
    require(path.absolute() == path.resolve() and not path.is_symlink(), "检查报告路径被重定向")
    if not path.exists():
        return None
    require(path.is_file() and path.stat().st_size <= MAX_REPORT, "检查报告无效或超限")
    return path.read_bytes()


async def _run_scope(candidate: Candidate, task: BenchmarkTask, scope: str,
                     binding: dict, folder: Path, timeout: float) -> dict:
    hidden = scope == "hidden"
    with candidate.workspace(hidden_root=task.repo_path / "hidden_tests" if hidden else None,
                             hidden_digest=binding["hidden_digest"] if hidden else None) as clean:
        require((clean.root / "hidden_tests").exists() == hidden, "终审隔离失效")
        with TemporaryDirectory(prefix=".checks-", dir=clean.root) as work:
            path = Path(work) / "result.xml"
            args = ["-q", "--tb=short", "--rootdir=.", "-o", "junit_family=legacy",
                    "--junit-prefix=" + _prefix(binding, scope), "--junitxml=" + clean.to_relative_posix(path)]
            if scope != "public":
                args.append(SCOPES[scope].split("/")[0])
            result = await clean.run_pytest(args, timeout_sec=timeout)
            data = _read_report(path)
            if data is not None:
                with (folder / (scope + ".xml")).open("xb") as stream:
                    stream.write(data)
            dependency = dependency_failure(result.stdout + "\n" + result.stderr)
            return dict(timed_out=result.timed_out, exit_code=result.exit_code,
                        dependency_error=bool(dependency), report_sha256=digest(data) if data is not None else None)


def _scope_results(folder: Path, binding: dict, scope: str, expected: list[str], raw: dict) -> dict:
    data = _read_report(folder / (scope + ".xml"))
    require(set(raw) == {"timed_out", "exit_code", "dependency_error", "report_sha256"}
            and raw["report_sha256"] == (digest(data) if data is not None else None)
            and type(raw["timed_out"]) is bool and type(raw["dependency_error"]) is bool
            and (type(raw["exit_code"]) is int or raw["timed_out"] and raw["exit_code"] is None),
            "检查状态或报告原件与回执不符")
    code = raw["exit_code"]
    if raw["timed_out"]:
        reason = "timeout"
    elif code in (125, 126, 127):
        reason = "environment_error"
    elif code not in (0, 1):
        reason = ("dependency_error" if raw["dependency_error"] else
                  {2: "collection_error", 3: "pytest_error", 4: "pytest_config_error",
                   5: "not_collected"}.get(code, "environment_error"))
    elif data is None:
        reason = "missing_report"
    else:
        return junit_results(data, expected, code, _prefix(binding, scope))
    return dict.fromkeys(expected, reason)


def summarize_checks(results: dict[str, dict], checks: Checklist) -> dict:
    """保留命中断言和不可判定两类证据。人工项永远不能用零条自动用例证明。"""
    require(set(results) == set(SCOPES) and all(sorted(results[s]) == checks.nodes[s] for s in SCOPES),
            "检查范围、实例缺失或漂移")
    reqs = {}
    for r in checks.items:
        states = {results["requirements"][n] for n in r.instances}
        reqs[r.id] = ("verified" if states == {"passed"} else
                      "failed" if "assertion" in states else "unverified")
    hidden = set(results["hidden"].values())
    hidden_status = ("passed" if hidden == {"passed"} else "assertion" if "assertion" in hidden
                     else sorted(hidden - {"passed"})[0])
    return dict(public=results["public"][TARGET], regression=results["public"][REGRESSION],
                hidden=hidden_status, requirements=reqs, manual=[r.id for r in checks.items if not r.tests],
                checks={s: {digest(n.encode()): status for n, status in items.items()}
                        for s, items in results.items()})


def read_judgment(folder: Path, binding: dict, checks: Checklist) -> dict:
    receipt = folder / "receipt.json"
    require(receipt.resolve() == receipt.absolute() and receipt.is_file(), "缺少独立回放凭据")
    record = json.loads(receipt.read_bytes())
    require(set(record) == {"binding", "scopes"} and record["binding"] == binding
            and set(record["scopes"]) == set(SCOPES), "回放关联了其他版本或试次")
    results = {s: _scope_results(folder, binding, s, checks.nodes[s], record["scopes"][s]) for s in SCOPES}
    status = summarize_checks(results, checks)
    passed = all(set(v.values()) == {"passed"} for v in results.values())
    return dict(**binding, **status, applied=binding["nonempty"],
                eligible=bool(binding["nonempty"] and passed and not status["manual"]),
                receipt_sha256=digest(receipt.read_bytes()), scopes=record["scopes"])


def check_image(image: str) -> None:
    require(image == IMAGE, "回放仅接受固定的 Docker 镜像 ID")
    info = subprocess.check_output(["docker", "image", "inspect", "--format",
                                    "{{.Id}} {{.Os}}/{{.Architecture}}", image],
                                   text=True, stderr=subprocess.DEVNULL, timeout=30)
    require(info.split() == [IMAGE, "linux/amd64"], "Docker 镜像或平台漂移")


def judge(task: BenchmarkTask, patch: Path | None, folder: Path,
          binding: dict, checks: Checklist, timeout_sec: float, *, state: CloseoutState | None = None) -> dict:
    async def run() -> dict:
        require(math.isfinite(timeout_sec) and timeout_sec > 0, "必须设置检查超时")
        with SandboxWorkspace(task.repo_path, mode="docker", docker_image=IMAGE) as box:
            candidate = _apply(box, patch, binding)
            if state is not None and patch is not None:
                delivery = freeze_delivery(candidate, run_id=binding["run_id"],
                                           stop_reason=binding["stop_reason"], closeout=state)
                require(delivery.digest == binding["delivery_id"], "净差异未绑定本次交付的终态")
            check_image(candidate.image)
            result = {s: await _run_scope(candidate, task, s, binding, folder, timeout_sec) for s in SCOPES}
            require(freeze_candidate(box).digest == candidate.digest, "验收期间工作副本已改变")
            return result

    scopes = asyncio.run(run())
    frozen = identity(task, checks)
    frozen.update(patch_identity(patch, frozen["baseline_digest"]))
    require(all(binding[key] == value for key, value in frozen.items()), "验收前后原件不一致")
    with (folder / "receipt.json").open("x", encoding="utf8") as stream:
        json.dump(dict(binding=binding, scopes=scopes), stream, sort_keys=True, allow_nan=False)
    return read_judgment(folder, binding, checks)


def replay_patch(task: BenchmarkTask, patch: Path | None, *, image: str = IMAGE, timeout_sec: float = 90) -> dict:
    """只校验真实补丁或原版。此接口没有试次、停止原因或模型成绩。"""
    require(image == IMAGE, "回放仅接受固定的 Docker 镜像 ID")
    checks = checklist(task.task_id)
    binding = identity(task, checks)
    binding.update(patch_identity(patch, binding["baseline_digest"]), kind="validation_only")
    with TemporaryDirectory(prefix="frozen-replay-") as folder:
        return judge(task, patch, Path(folder), binding, checks, timeout_sec)
