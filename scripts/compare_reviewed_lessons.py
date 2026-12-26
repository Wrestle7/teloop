"""只读复核材料与公开题面，离线比较候选域和召回策略。不运行模型或改动经验库。"""
from __future__ import annotations

import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

import sklearn
from sklearn.feature_extraction.text import TfidfVectorizer

from agent_harness.memory.store import ConflictPolicy, LightweightMemoryManager
from scripts.trace_review import published_lessons


DATA = Path(__file__).resolve().parents[1] / "benchmarks_real"
# EXPERIMENTS.md 指定的来源和验证题。只统计已登记的三组主题对应关系。
PAIRS = {("05", "06"), ("13", "10"), ("15", "16")}
TOP_K = 3
MIN_SCORE = 0.15


def main():
    records, sources = published_lessons(DATA, set(), extended=True)
    tasks = {t["id"]: t for t in json.loads((DATA / "manifest.json").read_text(encoding="utf8"))}
    targets = {k: v for k, v in tasks.items() if k not in sources.values()}
    # 只补上题库原有的真实仓库归属。审核正文、标签及时间戳不变。
    lessons = tuple(lesson.model_copy(update={"repo_scope": tasks[sources[key]]["repo"]})
                    for key, lesson in records.items())
    vectorizer = TfidfVectorizer(analyzer="char", ngram_range=(2, 4))
    texts = [" ".join([item.topic, *item.tags, item.lesson]) for item in lessons]
    vectors = vectorizer.fit_transform(texts)
    methods = {
        "disabled": (), "keyword": lessons, "suppress": lessons, "tag_pairs": lessons,
        "scoped_keyword": lessons, "scoped_pairs": lessons, "tfidf": lessons, "scoped_tfidf": lessons,
    }
    counts = {}
    with TemporaryDirectory(prefix="public-recall-") as tmp:
        for name, candidates in methods.items():
            manager = LightweightMemoryManager(
                top_k=TOP_K, min_score=MIN_SCORE, tag_pairs=name.endswith("pairs"),
                conflict_policy=ConflictPolicy.SUPPRESS if name == "suppress" else ConflictPolicy.ANNOTATE,
            )
            selected, conflicts = [], 0
            for target, task in targets.items():
                number = target[-2:]
                root = Path(tmp) / target
                if not root.exists():
                    root.mkdir()
                    copyfile(DATA / "checks" / number / "test_public.py", root / "test_public.py")
                scoped = name.startswith("scoped_")
                eligible = tuple(c for c in candidates if not scoped or c.repo_scope == task["repo"])
                if name.endswith("tfidf"):
                    query = f"{task['prompt']} {task['repo']} {target} test_public"
                    scores = (vectors @ vectorizer.transform([query]).T).toarray().ravel()
                    hits = [lessons[i] for i in scores.argsort()[::-1] if scores[i] >= MIN_SCORE
                            and lessons[i] in eligible][:TOP_K]
                else:
                    bundle = manager.load_for_task(repo_root=root, task=task["prompt"],
                                                   repo_label=task["repo"], lessons=eligible)
                    conflicts += len(bundle.conflict_groups)
                    hits = [c.lesson for c in bundle.selected_lessons]
                for hit in hits:
                    assert hit.source_task != target
                    selected.append((hit.source_task[-2:], number, hit.repo_scope != task["repo"]))
            matched = {(source, target) for source, target, _ in selected}
            counts[name] = dict(tasks=len({t for _, t in matched}), selected=len(selected),
                                cross_repo=sum(cross for _, _, cross in selected), conflicts=conflicts,
                                pairs=sorted(a + "->" + b for a, b in matched & PAIRS))
    print(json.dumps(dict(sklearn=sklearn.__version__, lessons=len(lessons), targets=len(targets),
                          top_k=TOP_K, min_score=MIN_SCORE, results=counts), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
