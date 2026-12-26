"""5 个自建任务仓库完整性自检 + 自动化评测与 A/B 报告单测。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from agent_harness.config import AgentConfig, SandboxMode
from agent_harness.evals import (
    load_benchmark_tasks,
    render_markdown_report,
    run_eval_suite,
)
from agent_harness.loop import LLMResponse
from agent_harness.sandbox import SandboxWorkspace, check_docker_available
from agent_harness.schemas import TokenUsage, ToolCall


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BENCHMARKS_DIR = PROJECT_ROOT / "benchmarks"


def test_all_five_benchmarks_load_and_fail_pytest_cleanly_before_fix() -> None:
    """基准自检：全部 20 个梯度任务仓库（含 v1 原始 5 条 + v2 扩容 15 条）元数据合法、配齐 hidden_tests/、沙盒物理隔离且未修复态均报断言失败（exit_code=1）。"""
    tasks = load_benchmark_tasks(BENCHMARKS_DIR)
    assert len(tasks) >= 20
    ids = [t.task_id for t in tasks]
    for v1_id in (
        "task_01_rate_limiter",
        "task_02_ini_parser",
        "task_03_lru_cache",
        "task_04_cart_discount",
        "task_05_task_dag",
    ):
        assert v1_id in ids
    diffs = {t.difficulty for t in tasks}
    assert diffs == {"easy", "medium", "hard"}

    async def _check_all() -> None:
        for task in tasks:
            assert (task.repo_path / "hidden_tests").is_dir(), f"{task.task_id} missing hidden_tests/"
            with SandboxWorkspace(task.repo_path) as sb:
                # 验证运行期物理隔离：沙盒中绝不能出现 hidden_tests/
                assert not (sb.root / "hidden_tests").exists()
                res = await sb.run_pytest(["-q"], timeout_sec=15.0)
                assert res.timed_out is False, f"{task.task_id} timed out!"
                assert res.exit_code == 1, (
                    f"{task.task_id} expected pytest assertion failure (exit_code=1), "
                    f"got exit_code={res.exit_code}\n{res.stdout}\n{res.stderr}"
                )

    asyncio.run(_check_all())


def test_eval_suite_ab_masking_and_trial_isolation(tmp_path: Path) -> None:
    """离线验证自动化评测引擎：A/B 开/关折叠对比、实时 trials.jsonl 落盘、单试次异常隔离与报告渲染。"""
    # 造 2 个微型任务用于快速离线测试
    bench = tmp_path / "mini_bench"
    for idx in (1, 2):
        tdir = bench / f"task_0{idx}_demo"
        (tdir / "src").mkdir(parents=True)
        (tdir / "tests").mkdir(parents=True)
        (tdir / "task.json").write_text(
            json.dumps(
                {
                    "task_id": f"task_0{idx}_demo",
                    "title": f"Demo {idx}",
                    "bug_type": "logic",
                    "prompt": f"修复 task {idx}",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (tdir / "src" / "mod.py").write_text("def val():\n    return 0\n", encoding="utf-8", newline="\n")
        (tdir / "tests" / "test_mod.py").write_text(
            "from src.mod import val\ndef test_val():\n    assert val() == 1\n",
            encoding="utf-8",
            newline="\n",
        )

    tasks = load_benchmark_tasks(bench)
    assert len(tasks) == 2

    class _DynamicFakeLLM:
        """task_01 修复成功并按收到的消息字符数模拟 prompt_tokens；task_02 故意抛异常测隔离。"""

        def __init__(self, cfg: AgentConfig) -> None:
            self.cfg = cfg
            self.step = 0

        async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
            self.step += 1
            prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
            usage = TokenUsage(
                prompt_tokens=prompt_chars,
                completion_tokens=30,
                total_tokens=prompt_chars + 30,
                cost_usd=0.001,
            )
            if "修复 task 2" in str(messages[1].get("content", "")):
                raise ValueError("simulated non-recoverable error on task 2")

            if self.step == 1:
                return LLMResponse(
                    tool_calls=[ToolCall(id="r1", name="read_file", arguments_raw='{"path":"src/mod.py"}')],
                    usage=usage,
                )
            if self.step == 2:
                return LLMResponse(
                    tool_calls=[ToolCall(id="r2", name="read_file", arguments_raw='{"path":"tests/test_mod.py"}')],
                    usage=usage,
                )
            if self.step == 3:
                return LLMResponse(
                    tool_calls=[
                        ToolCall(
                            id="e1",
                            name="edit_file",
                            arguments_raw=json.dumps(
                                {"path": "src/mod.py", "old_text": "return 0", "new_text": "return 1"}
                            ),
                        )
                    ],
                    usage=usage,
                )
            return LLMResponse(content="修复完成！", usage=usage)

    cfg = AgentConfig(max_steps=6, keep_recent_tool_messages=1)
    report = asyncio.run(
        run_eval_suite(
            config=cfg,
            tasks=tasks,
            repeats=2,
            ab_masking=True,
            output_dir=tmp_path / "runs",
            eval_id="eval-smoke-ab",
            llm_factory=lambda c: _DynamicFakeLLM(c),
        )
    )

    assert len(report.variants) == 2
    assert len(report.trials) == 8  # 2 variants × 2 tasks × 2 repeats

    # 每组 4 趟：task_01 过 2 趟，task_02 异常隔离挂 2 趟 -> Pass@1 = 50%
    for v in report.variants:
        assert v.total_trials == 4
        assert v.passed_trials == 2
        assert v.pass_at_1 == 0.5
        assert v.per_task_pass_rate == {"task_01_demo": 1.0, "task_02_demo": 0.0}

    # 校验实时 trials.jsonl、report.json、report.md 全部完整落盘
    run_dir = Path(report.output_dir)
    assert len((run_dir / "trials.jsonl").read_text(encoding="utf-8").splitlines()) == 8
    assert (run_dir / "report.json").exists()
    md = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "A/B 对照结论" in md
    assert "随机波动影响" in md
    assert "分难度梯度拆解" in md
    assert "INFRA_OR_RUNTIME_ERROR" in md
    assert render_markdown_report(report) == md


@pytest.mark.parametrize("mode", list(SandboxMode))
def test_hidden_tests_catch_public_overfitting_and_concurrent_runner_preserves_integrity(
    tmp_path: Path,
    mode: SandboxMode,
) -> None:
    """验证 SWE-bench 公开/隐藏测试分离防硬编码作弊 + 4 路并发跑批原子落盘。"""
    docker = mode == SandboxMode.DOCKER
    cfg = AgentConfig(max_steps=5, sandbox_mode=mode)
    if docker:
        status = check_docker_available(cfg.docker_image)
        if not status.ready:
            pytest.skip(status.detail)

    bench = tmp_path / "holdout_bench"
    tdir = bench / "task_01_overfit"
    (tdir / "src").mkdir(parents=True)
    (tdir / "tests").mkdir(parents=True)
    (tdir / "hidden_tests").mkdir(parents=True)
    (tdir / "task.json").write_text(
        json.dumps(
            {
                "task_id": "task_01_overfit",
                "title": "Overfit demo",
                "bug_type": "logic",
                "difficulty": "medium",
                "prompt": "修复 add(a, b)",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (tdir / "src" / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8", newline="\n"
    )
    (tdir / "tests" / "test_calc.py").write_text(
        "from pathlib import Path\nfrom src.calc import add\n"
        "def test_public():\n"
        + ("    assert Path('/.dockerenv').exists()\n" if docker else "")
        + "    assert add(2, 3) == 5\n",
        encoding="utf-8",
        newline="\n",
    )
    (tdir / "hidden_tests" / "test_hidden_calc.py").write_text(
        "from pathlib import Path\nfrom src.calc import add\n"
        "def test_hidden():\n"
        + ("    assert Path('/.dockerenv').exists()\n" if docker else "    assert add(10, 20) == 30\n"),
        encoding="utf-8",
        newline="\n",
    )

    tasks = load_benchmark_tasks(bench)

    class _CheatingHardcodeLLM:
        """故意在源码里硬编码 return 5 专凑公开用例 add(2, 3) == 5。"""

        def __init__(self) -> None:
            self.step = 0

        async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
            self.step += 1
            usage = TokenUsage(prompt_tokens=80, completion_tokens=20, total_tokens=100, cost_usd=0.0)
            if self.step == 1:
                return LLMResponse(
                    tool_calls=[
                        ToolCall(
                            id="e1",
                            name="edit_file",
                            arguments_raw=json.dumps(
                                {"path": "src/calc.py", "old_text": "return a - b", "new_text": "return 5"}
                            ),
                        )
                    ],
                    usage=usage,
                )
            return LLMResponse(content="公开测试已通过！", usage=usage)

    report = asyncio.run(
        run_eval_suite(
            config=cfg,
            tasks=tasks,
            repeats=1 if docker else 4,
            ab_masking=False,
            output_dir=tmp_path / "runs",
            eval_id="eval-holdout-concurrent",
            llm_factory=lambda _: _CheatingHardcodeLLM(),
            concurrency=4,
        )
    )

    assert report.concurrency == 4
    if docker:
        trial, = report.trials
        assert trial.public_passed is True
        assert trial.hidden_passed is True
        assert trial.verifier_reason == "public_and_hidden_passed"
        return
    assert len(report.trials) == 4
    # 全部 4 趟均被隐藏测试揪出硬编码作弊：public_passed=True, hidden_passed=False, passed=False
    for tr in report.trials:
        assert tr.public_passed is True
        assert tr.hidden_passed is False
        assert tr.passed is False
        assert tr.verifier_reason == "hidden_tests_failed"

    md = render_markdown_report(report)
    assert "OVERFIT_PUBLIC_TESTS" in md
    assert len((Path(report.output_dir) / "trials.jsonl").read_text(encoding="utf-8").splitlines()) == 4
