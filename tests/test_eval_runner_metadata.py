"""Eval results record what produced them (LT-50)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval"))

from eval.runner import _run_metadata  # noqa: E402


def test_run_metadata_has_everything_needed_to_compare_runs() -> None:
    meta = _run_metadata("ollama/qwen2.5:7b", 3000, 30)

    assert meta["model"] == "ollama/qwen2.5:7b"
    assert meta["view_budget"] == 3000
    assert meta["cases"] == 30
    assert set(meta) >= {"git_commit", "logtldr_version", "timestamp"}