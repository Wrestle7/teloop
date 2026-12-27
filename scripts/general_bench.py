"""通用任务包的离线校验、公开数据导出与独立评分。在仓库根部运行 python -m scripts.general_bench。"""
from __future__ import annotations

import argparse
import ast
import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter

from agent_harness.evals.runner import BenchmarkTask, load_benchmark_tasks, run_hidden_tests_holdout
from agent_harness.loop.coverage import verify_requirements
from agent_harness.loop.verifier import PytestCompletionVerifier
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.candidate import freeze_candidate, is_test_rel_path, tree_hashes
from agent_harness.sandbox.patch import checked_path, manifest_digest
from agent_harness.tools.permissions import AutoApprovePolicy


PROJECT = Path(__file__).resolve().parents[1]
ROOT = PROJECT / "benchmarks_general" / "v1"
IDS = tuple(f"task_{group}{i:02d}" for group, count in (("g", 24), ("c", 6)) for i in range(1, count + 1))
PUBLIC = "acceptance/test_public.py"
HIDDEN = "hidden_tests/test_hidden.py"


@dataclass(frozen=True)
class Suite:
    key: str
    root: Path
    ids: tuple[str, ...]
    coding: frozenset[str]


SUITES = {"dev": Suite("dev", ROOT, IDS, frozenset(IDS[24:]))}
for group in ("a", "b"):
    ids = tuple(f"task_{group}{i:02d}" for i in range(1, 13))
    SUITES[group] = Suite(group, PROJECT / ".private" / "general-holdout" / group, ids, frozenset(ids[10:]))
BY_ID = {name: suite for suite in SUITES.values() for name in suite.ids}


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, str_min_length=1)
    title: str
    url: HttpUrl
    version: str


class Card(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, str_min_length=1)
    task_id: str
    domain: str
    capabilities: list[str] = Field(min_length=3, max_length=6)
    challenge: str
    sources: list[Source] = Field(min_length=1)
    deliverables: list[str] = Field(min_length=1)


def require(ok: object, where: str) -> None:
    if not ok:
        raise ValueError(where)


def nodes(path: Path, rel: str, minimum: int) -> set[str]:
    functions = [n for n in ast.parse((path / rel).read_bytes()).body
                 if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")]
    result = {f"{rel}::{func.name}" for func in functions}
    require(len(result) == len(functions) >= minimum and not any(f.decorator_list for f in functions),
            f"{path.name}/{rel} 实例缺失、重复或有装饰器")
    return result


@dataclass(frozen=True)
class Case:
    task: BenchmarkTask
    card: Card
    files: dict[str, str]
    holdout: str
    reference: Path
    public_count: int
    hidden_count: int

    @property
    def suite(self) -> Suite:
        return BY_ID[self.task.task_id]

    @property
    def coding(self) -> bool:
        return self.task.task_id in self.suite.coding

    def record(self, *, plain: bool = False) -> dict:
        """只从作答副本和题卡生成记录。编程题的补丁链接和实例号只留给评分者。"""
        require(tree_hashes(self.task.repo_path, source=True) == self.files,
                f"{self.task.task_id} 导出前文件已变化")
        public = {name: (self.task.repo_path / name).read_text(encoding="utf-8")
                  for name in sorted(self.files)}
        if plain:
            require(not self.coding, "纯业务导出仅支持非编程题")
            del public[PUBLIC], public["task.json"]
            return dict(task_id=self.task.task_id, title=self.task.title, difficulty=self.task.difficulty,
                        prompt=self.task.prompt, requirements=[item.text for item in self.task.requirements],
                        deliverables=self.card.deliverables, files=public)
        metadata = self.card.model_dump(mode="json")
        if self.suite.key != "dev":
            metadata = {"deliverables": self.card.deliverables}
        elif self.coding:
            metadata["sources"] = [{
                "title": "SWE-bench Verified",
                "url": "https://huggingface.co/datasets/princeton-nlp/SWE-bench_Verified",
                "version": "test 分区，独立改编",
            }]
        return {**json.loads(public["task.json"]), **metadata, "files": public}


def inspect_case(task: BenchmarkTask) -> Case:
    parent, name = task.repo_path.parent.parent, task.task_id
    require(name in BY_ID and task.repo_path == BY_ID[name].root / "tasks" / name, f"{name} 题号或路径无效")
    card = Card.model_validate_json((parent / "cards" / f"{name}.json").read_bytes())
    require(name == card.task_id and task.difficulty == "hard", f"{name} 的难度或题卡不匹配")
    require(all(s.url.scheme == "https" and not s.url.username and not s.url.password for s in card.sources),
            f"{name} 需要可公开引用的 HTTPS 来源")
    require(len(set(card.capabilities)) == len(card.capabilities), f"{name} 重复能力标签")
    public = nodes(task.repo_path, PUBLIC, 2)
    hidden = nodes(task.repo_path, HIDDEN, 3)
    require(len(task.requirements) >= 2 and all(r.tests and set(r.tests) <= public for r in task.requirements),
            f"{name} 缺少映射到公开测试的交付要求")
    visible = tree_hashes(task.repo_path, source=True)
    holdout = tree_hashes(task.repo_path / "hidden_tests")
    reference = parent / "solutions" / name
    answers = tree_hashes(reference)
    require(len(answers) == len(card.deliverables) and set(answers) == set(card.deliverables),
            f"{name} 参考文件和交付清单不符")
    require(all(p in visible and not is_test_rel_path(p) and visible[p] != h for p, h in answers.items()),
            f"{name} 参考文件没有对应模板、试图改测试或与模板相同")
    extra = set(visible) - {"task.json", PUBLIC} - set(answers)
    require(len(extra) >= 2 and all(p.startswith("acceptance/") and
            Path(p).suffix.lower() in {".csv", ".tsv", ".json", ".txt", ".md"} for p in extra),
            f"{name} 材料不足或含未登记文件 {sorted(extra)}")
    require(set(holdout) == {"test_hidden.py"} and HIDDEN not in visible, f"{name} 终审布局无效")
    if name in BY_ID[name].coding:
        require(len(answers) >= 2 and all(p.endswith(".py") for p in answers), f"{name} 需要跨模块代码交付")
    else:
        require("answer.json" in answers and all(Path(p).suffix in {".json", ".md", ".csv"} for p in answers),
                f"{name} 通用交付必须是数据或文稿")
    for folder, names in ((task.repo_path, visible), (reference, answers)):
        for rel in names:
            content = checked_path(folder, rel).read_text(encoding="utf-8")
            require(content.strip() and "\x00" not in content, f"{name}/{rel} 为空或非文本")
            if rel.endswith(".json"):
                json.loads(content)
            elif rel.endswith(".py"):
                ast.parse(content, filename=rel)
    return Case(task, card, visible, manifest_digest(holdout), reference, len(public), len(hidden))


def fingerprint(suite: Suite) -> str:
    """对私有批次的公开题面、评分程序、来源、参考与对照做可跨行尾的完整性核对。"""
    files = {}
    for path in sorted(suite.root.rglob("*")):
        require(not path.is_symlink() and path.resolve() == path, "题库中不能包含重定向路径")
        if path.is_file():
            data = path.read_text(encoding="utf-8").encode("utf-8")
            files[path.relative_to(suite.root).as_posix()] = sha256(data).hexdigest()
    return manifest_digest(files)


def dataset(key: str = "dev") -> list[Case]:
    suite = SUITES[key]
    if not suite.root.is_dir():
        raise FileNotFoundError(f"本机未安装 {key} 题包，请按说明单独解封对应批次。")
    if key != "dev":
        sealed = json.loads((ROOT.parent / "holdouts.json").read_bytes())
        require(fingerprint(suite) == sealed[key]["sha256"], f"批次 {key} 文件与冻结清单不一致")
    tasks = {t.task_id: t for t in load_benchmark_tasks(suite.root / "tasks")}
    require(set(tasks) == set(suite.ids), f"{key} 的题号与预定集合不符")
    require(len({t.prompt for t in tasks.values()}) == len({t.title for t in tasks.values()}) == len(suite.ids),
            "发现相同题名或委托")
    return [inspect_case(tasks[name]) for name in suite.ids]


def export(cases: list[Case], path: Path, *, plain: bool = False) -> None:
    data = [json.dumps(case.record(plain=plain), ensure_ascii=False, separators=(",", ":")) for case in cases]
    with path.open("x", encoding="utf-8", newline="\n") as output:
        output.writelines(line + "\n" for line in data)


class Control(BaseModel):
    """通用题替换参考交付中的数据。编程题只采用一个参考模块，其余仍是题目原件。"""
    model_config = ConfigDict(extra="forbid", strict=True)
    label: str = Field(min_length=1)
    accept: bool
    replace: dict[str, str | dict] = Field(default_factory=dict)
    module: str | None = None

    def files(self, case: Case) -> dict[str, bytes]:
        names = set(case.card.deliverables)
        values = {p: checked_path(case.reference, p).read_bytes() for p in names}
        if case.coding:
            require(not self.replace and self.module in names and len(names) > 1 and not self.accept,
                    f"{self.label} 只允许采用一个参考模块")
            return {self.module: values[self.module]}
        require(self.module is None and set() < set(self.replace) <= names, f"{self.label} 对照文件不符")
        for name, data in self.replace.items():
            if name.endswith(".json"):
                require(isinstance(data, dict) and data != json.loads(values[name]),
                        f"{self.label} 对照 JSON 无变化或类型不符")
                data = json.dumps(data, ensure_ascii=False)
            require(isinstance(data, str) and data.strip() and data.strip() != values[name].decode().strip(),
                    f"{self.label} 对照内容无效")
            values[name] = data.encode("utf-8")
        return values


def controls(cases: list[Case]) -> dict[str, list[Control]]:
    suite = cases[0].suite
    require(all(case.suite == suite for case in cases), "禁止混合不同测试批次")
    items = TypeAdapter(dict[str, list[Control]]).validate_json((suite.root / "controls.json").read_bytes())
    require(set(items) == set(suite.ids), "对照组与题号不一致")
    for case in cases:
        rows = items[case.task.task_id]
        require(sum(not row.accept for row in rows) == 1 and len(rows) <= 2,
                f"{case.task.task_id} 应含一份错误交付和至多一份合法异解")
        for row in rows:
            row.files(case)
    return items


def stage(box: SandboxWorkspace, case: Case, source: Path | Control | None) -> None:
    box.freeze_baseline()
    require(dict(box.baseline.files) == case.files, f"{case.task.task_id} 公开副本与原件不符")
    if source is None:
        return
    if isinstance(source, Control):
        changes = source.files(case)
    else:
        source = source.absolute()
        require(set(tree_hashes(source)) == set(case.card.deliverables),
                f"提交目录只应包含 {case.card.deliverables}")
        changes = {rel: checked_path(source, rel).read_bytes() for rel in case.card.deliverables}
    for rel, content in changes.items():
        target = checked_path(box.root, rel)
        box.changes[rel] = target.read_bytes(), content
        target.write_bytes(content)


async def evaluate(case: Case, source: Path | Control | None, *, mode: Literal["local", "docker"],
                   work: Path) -> dict:
    """复用正式评分路径。为检查题目质量，原始副本也独立跑一次终审。"""
    task = case.task
    if mode == "local" and isinstance(source, Path) and source != case.reference and case.coding:
        raise ValueError("外部代码交付只能在 Docker 中评分")
    with SandboxWorkspace(task.repo_path, mode=mode, work_parent=work) as box:
        stage(box, case, source)
        candidate = freeze_candidate(box)
        public = await PytestCompletionVerifier(box).verify()
        hidden, reason = await run_hidden_tests_holdout(
            task.repo_path, box.root, sandbox=box, candidate=candidate, hidden_digest=case.holdout,
        )
        obligations = {}
        if public.passed:
            evidence, ran = await verify_requirements(
                box, task.requirements, 1, 0, AutoApprovePolicy(), 30, expected_digest=candidate.digest,
            )
            require(ran, f"{task.task_id} 没有执行交付要求")
            obligations = {name: item.status for name, item in evidence.items()}
        require(freeze_candidate(box).digest == candidate.digest, f"{task.task_id} 评分期间文件改变")
        return dict(task_id=task.task_id, public=public.reason, hidden=reason, requirements=obligations,
                    passed=public.passed and hidden is True and len(obligations) == len(task.requirements)
                    and set(obligations.values()) == {"verified"})


async def verify(cases: list[Case], mode: str, work: Path) -> None:
    for case in cases:
        base = await evaluate(case, None, mode=mode, work=work)
        require(base["public"] == "pytest_failed" and base["hidden"] == "hidden_tests_failed",
                f"原题未在两次检查中正常失败 {base}")
        ref = await evaluate(case, case.reference, mode=mode, work=work)
        require(ref["passed"], f"参考交付失败 {ref}")
        print(f"{case.task.task_id}  原题两次未通过，参考交付通过，公开 {case.public_count}，"
              f"终审 {case.hidden_count}，交付要求 {len(case.task.requirements)}", flush=True)


async def contrast(cases: list[Case], mode: str, work: Path) -> None:
    samples = controls(cases)
    accepted = 0
    for case in cases:
        name = case.task.task_id
        for item in samples[name]:
            summary = item.label if case.suite.key == "dev" else name
            score = await evaluate(case, item, mode=mode, work=work)
            require(score["public"] == "pytest_passed" and set(score["requirements"].values()) == {"verified"},
                    f"此对照应通过公开检查 {summary} {score}")
            require(score["passed"] == item.accept and (item.accept or score["hidden"] == "hidden_tests_failed"),
                    f"终审结果与对照不一致 {summary} {score}")
            accepted += item.accept
            if case.suite.key == "dev":
                print(name, "接受" if item.accept else "拒绝", item.label, flush=True)
    print(f"实测拒绝 {len(cases)} 份错误交付，接受 {accepted} 份合法异解")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=SUITES, default="dev", help="默认只加载开发集。a 和 b 各自独立安装。")
    sub = parser.add_subparsers(required=True, dest="action")
    sub.add_parser("check", help="检查题库结构、公开映射和交付边界")
    dump = sub.add_parser("export", help="导出自含材料的公开 JSONL，不覆盖已存在的文件")
    dump.add_argument("output", type=Path)
    dump.add_argument("--general-only", action="store_true", help="只发通用题材料、模板和文字要求，排除 Python 测试")
    for name, help_text in (("verify", "复验原题和参考交付"), ("contrast", "复验非空错误交付和合法异解")):
        test = sub.add_parser(name, help=help_text)
        test.add_argument("--task-id", action="append")
        test.add_argument("--sandbox", choices=["docker", "local"], default="docker")
    grade = sub.add_parser("grade", help="离线评分单题，提交目录只放题卡要求的文件")
    grade.add_argument("task_id")
    grade.add_argument("submission", type=Path)
    args = parser.parse_args()
    requested = getattr(args, "task_id", None) or []
    if isinstance(requested, str):
        requested = [requested]
    if not set(requested).issubset(SUITES[args.suite].ids):
        parser.error("题号不属于所选批次，请检查 --suite 与题号")
    cases = dataset(args.suite)
    if args.action == "check":
        controls(cases)
    elif args.action == "export":
        if args.general_only:
            cases = [case for case in cases if not case.coding]
        export(cases, args.output, plain=args.general_only)
        print(f"已导出 {len(cases)} 题到 {args.output}")
        return 0
    else:
        work = PROJECT / ".tmp_sandbox" / "general" / "checks" / args.suite
        work.mkdir(parents=True, exist_ok=True)
        if args.action == "grade":
            case = next(item for item in cases if item.task.task_id == args.task_id)
            mode = "docker" if case.coding else "local"
            score = asyncio.run(evaluate(case, args.submission, mode=mode, work=work))
            print(json.dumps(score, ensure_ascii=False))
            return 0 if score["passed"] else 1
        chosen = [c for c in cases if not requested or c.task.task_id in requested]
        run = verify if args.action == "verify" else contrast
        asyncio.run(run(chosen, args.sandbox, work))
        cases = chosen
    print(f"{len(cases)} 题，{sum(c.public_count for c in cases)} 项公开检查，"
          f"{sum(c.hidden_count for c in cases)} 项终审检查，"
          f"{sum(len(c.task.requirements) for c in cases)} 条交付要求")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
