"""探索助手只能引用自己实际看过的位置。父对话不复制原始搜索内容。"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from agent_harness.sandbox.workspace import PathViolationError, SandboxWorkspace
from agent_harness.schemas import ToolCall


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence: str = Field(pattern=r"^E[1-9][0-9]?$")
    reason: str = Field(min_length=1, max_length=180)


class BranchFinding(Finding):
    condition: str = Field(default="", max_length=80)
    expected: StrictBool | None = None


class Brief(BaseModel):
    model_config = ConfigDict(extra="forbid")
    findings: list[Finding] = Field(max_length=3)
    check: str = Field(default="", max_length=200)


@dataclass(frozen=True)
class Evidence:
    path: str
    start: int
    end: int
    source: str
    call_id: str
    file_digest: str = ""
    node: str = "explorer"
    revision: int = 0

    @property
    def location(self):
        return f"{self.path}:{self.start}" + (f"-{self.end}" if self.start != self.end else "")

    def reference(self, key: str) -> dict:
        return dict(node=self.node, id=key, path=self.path, first=self.start, last=self.end,
                    tool=self.source, call_id=self.call_id, file_digest=self.file_digest,
                    revision=self.revision, conflict=False)


class EvidenceBook:
    def __init__(self, box: SandboxWorkspace, *, node: str = "explorer", revision: int = 0):
        self.box = box
        self.node, self.revision = node, revision
        self.items: dict[str, Evidence] = {}
        self.ids: dict[str, str] = {}

    def source(self, name: str) -> tuple[str, list[str], str] | None:
        if (not isinstance(name, str) or len(name) > 220 or not name.isprintable()
                or Path(name).is_absolute() or "hidden_tests" in name.lower().replace("\\", "/").split("/")):
            return None
        try:
            file = self.box.resolve_path(name, must_exist=True)
            path = self.box.to_relative_posix(file)
            if not file.is_file() or file.stat().st_size > 1_000_000 or len(path) > 220:
                return None
            data = file.read_bytes()
            return path, data.decode("utf8", errors="replace").splitlines(), sha256(data).hexdigest()
        except (OSError, PathViolationError):
            return None

    def register(self, evidence: Evidence) -> str | None:
        if evidence.node != self.node or evidence.revision != self.revision:
            return None
        key = self.ids.get(evidence.location)
        if key:
            return key if self.items[key].file_digest == evidence.file_digest else None
        if len(self.items) >= 36:
            return None
        key = f"E{len(self.items) + 1}"
        self.items[key] = evidence
        self.ids[evidence.location] = key
        return key

    def observe(self, call: ToolCall, visible: str) -> list[str]:
        # 只看送到子模型的完整行。再次比对工作区，避免把工具输出中的任意文本当成真实位置。
        found = []
        if call.name == "read_file":
            try:
                obj = json.loads(call.arguments_raw)
            except ValueError:
                return []
            if not isinstance(obj, dict):
                return []
            source = self.source(obj.get("path", ""))
            if source:
                path, lines, digest = source
                low, high = obj.get("start_line", 1), obj.get("end_line") or len(lines)
                if type(low) is not int or type(high) is not int:
                    return []
                start, end = 0, 0
                for line in visible.splitlines():
                    match = re.fullmatch(r"L([0-9]{1,9}): (.*)", line)
                    if not match:
                        continue
                    number = int(match[1])
                    if (not 1 <= number <= len(lines) or not low <= number <= high
                            or lines[number - 1] != match[2]):
                        continue
                    if start and number != end + 1:
                        found.append(Evidence(path, start, end, call.name, call.id, digest, self.node, self.revision))
                        start = 0
                    start, end = start or number, number
                if start:
                    found.append(Evidence(path, start, end, call.name, call.id, digest, self.node, self.revision))
        elif call.name == "grep":
            inspected = set()
            for line in visible.splitlines():
                match = re.fullmatch(r"([^:\n]+):([0-9]{1,9}): (.*)", line)
                if not match or match[1] in inspected:
                    continue
                if len(inspected) == 5:
                    break
                inspected.add(match[1])
                source = self.source(match[1])
                if source:
                    path, lines, digest = source
                    n = int(match[2])
                    if 1 <= n <= len(lines) and lines[n - 1].strip() == match[3]:
                        found.append(Evidence(path, n, n, call.name, call.id, digest, self.node, self.revision))
        return list(dict.fromkeys(key for item in found if (key := self.register(item))))

    def valid(self, ref: dict) -> bool:
        if (ref.get("node") != self.node or ref.get("revision") != self.revision
                or not re.fullmatch(r"E[1-9][0-9]?", str(ref.get("id")))
                or not ref.get("call_id") or ref.get("tool") not in {"read_file", "grep", "diff", "public_check"}):
            return False
        if self.items:
            origin = self.items.get(ref["id"])
            if origin is None or any(ref.get(key) != value for key, value in origin.reference(ref["id"]).items()
                                     if key != "conflict"):
                return False
        source = self.source(ref.get("path"))
        first, last = ref.get("first"), ref.get("last")
        return bool(source and source[0] == ref["path"] and source[2] == ref.get("file_digest")
                    and type(first) is int and type(last) is int and 1 <= first <= last <= len(source[1]))

    def resolve(self, text: str, *, review: bool = False) -> dict:
        """解析本节点的候选引用。单个编号无效或重复时仍保留其他有效项。"""
        raw = text.strip()
        if raw.startswith(("```json\n", "```\n")) and raw.endswith("```"):
            raw = raw.partition("\n")[2][:-3].strip()
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            obj = None
        items = obj.get("findings") if isinstance(obj, dict) else None
        allowed = {"findings"} if review else {"findings", "check"}
        if not isinstance(items, list) or len(items) > (2 if review else 3) or obj.keys() - allowed:
            return advice(self.revision, reason="invalid_brief", rejected=1)
        if review and not items:
            return dict(advice(self.revision, reason="no_findings"), status="completed")
        notes, predictions, evidence = {}, {}, []
        malformed = 0
        for item in items:
            try:
                finding = ReviewFinding.model_validate(item) if review else BranchFinding.model_validate(item)
            except ValidationError as exc:
                if any(err["loc"] != ("evidence",) or err["type"] == "missing" for err in exc.errors()):
                    malformed += 1
                continue
            key = finding.evidence
            if key not in self.items:
                continue
            ref = self.items[key].reference(key)
            if not self.valid(ref):
                continue
            if review:
                fields = [finding.behavior, finding.trigger, finding.check]
                if not all(_plain(value) for value in fields):
                    continue
                note = f"可能遗漏 {_plain(fields[0])}，触发条件 {_plain(fields[1])}，建议验证 {_plain(fields[2])}"
            else:
                note = _plain(finding.reason)
                if finding.expected is not None:
                    condition = _plain(finding.condition)
                    if not note or not condition:
                        continue
                    predictions.setdefault(key, []).append([condition, finding.expected])
                    note += f"（{condition} 预期为 {finding.expected}）"
            if not note or note in notes.get(key, ()):
                continue
            if key not in notes:
                evidence.append(ref)
            notes.setdefault(key, []).append(note)
        # 同一片段可以同时揭示多处问题，计数分别按有效定位和不同说明计算。
        accepted_notes = sum(map(len, notes.values()))
        reason = "invalid_brief" if malformed and malformed == len(items) else "no_valid_citation"
        result = advice(self.revision, evidence=evidence, rejected=len(items) - accepted_notes,
                        reason="" if evidence else reason)
        result.update(notes=notes, predictions=predictions,
                      check=_plain(obj.get("check", "")) if evidence and not review else "")
        return result

    def handoff(self, text: str):
        # 不信任自由文本中的路径。模型只能选择已登记编号，解释仍是待验证的假设。
        raw = text.strip()
        if raw.startswith(("```json\n", "```\n")) and raw.endswith("```"):
            raw = raw.partition("\n")[2][:-3].strip()
        try:
            brief = Brief.model_validate_json(raw)
        except ValidationError:
            brief = None
        rejected = 0
        refs = {}
        if brief:
            for finding in brief.findings:
                if finding.evidence not in self.items:
                    rejected += 1
                else:
                    refs.setdefault(finding.evidence, " ".join(finding.reason.split()))
        fallback = ""
        if not refs:
            fallback = "invalid_brief" if brief is None else "no_valid_citation"
            for key in sorted(self.items, key=lambda k: self.items[k].source != "read_file")[:3]:
                refs[key] = ""
        lines = []
        delivered = {}
        for key, note in refs.items():
            ev = self.items[key]
            line = f"[{key}] {ev.location}"
            if note:
                line += "  假设 " + note
            if sum(len(t) + 1 for t in lines) + len(line) > 1200:
                break
            lines.append(line)
            delivered[key] = dict(path=ev.path, first=ev.start, last=ev.end,
                                  tool=ev.source, call_id=ev.call_id)
        if brief and not fallback and brief.check:
            remaining = 1200 - sum(len(t) + 1 for t in lines)
            if remaining >= 30:
                lines.append(("待验证 " + " ".join(brief.check.split()))[:remaining])
        return "\n".join(lines), dict(observed=len(self.items), cited=delivered, rejected=rejected,
                                      fallback=fallback, verified_count=0 if fallback else len(delivered))


class ReviewFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    evidence: str = Field(pattern=r"^E[1-9][0-9]?$")
    behavior: str = Field(min_length=1, max_length=100)
    trigger: str = Field(min_length=1, max_length=100)
    check: str = Field(min_length=1, max_length=100)


def _plain(text: str) -> str:
    """位置由簿内编号渲染，假设说明不能另带路径、网址或行号。"""
    if not isinstance(text, str) or len(text) > 200:
        return ""
    if re.search(r"[/\\]|[\w.-]+\.(?:py|md|json|toml|js|yml|yaml)\b|:\d+|(?<![a-z0-9_])[LE]\d+|第?\d+\s*行", text, re.I):
        return ""
    return " ".join(text.split())


def advice(revision: int, *, reason: str, evidence: list[dict] | None = None,
           rejected: int = 0, summary: str = "", conflicts: int = 0) -> dict:
    return dict(status="completed" if evidence else "degraded", reason=reason, revision=revision,
                evidence=evidence or [], accepted=len(evidence or []), rejected=rejected,
                summary=summary, summary_chars=len(summary), conflicts=conflicts)


def advice_metrics(result: dict) -> dict:
    """主 Trace 只保存可核对的定位和计数，原始假设与工具内容留在私有节点。"""
    return {key: result[key] for key in (
        "status", "reason", "revision", "accepted", "rejected", "conflicts", "evidence", "summary_chars",
    ) if key in result}
