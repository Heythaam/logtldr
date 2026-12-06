"""Readable refuse-gate messages (LT-54).

Proves:
  - describe_refusal gives a plain sentence for every gate outcome
  - Terminal and JSON output both show it, in full
  - A not_enough_signal that did NOT come from the gate (e.g. citations
    rejected) still shows the generic sentence, never the rejected LLM claim
  - Long verdicts wrap instead of being cut off
"""

import io
import json
from datetime import datetime

import pytest

from logtldr.main import main
from logtldr.models import Anomaly, FinalSummary, Hypothesis, LogLine
from logtldr.refuse_gate import check_refuse_gate, describe_refusal
from logtldr.renderer import format_verdict, render_json, render_terminal


def _line(i: int, level: str = "INFO", fmt: str = "plaintext") -> LogLine:
    return LogLine(line_id=i, original_text="msg", redacted_text="msg", level=level,
                   message="msg", source_format=fmt, timestamp=datetime.now())


ANOMALY = [Anomaly(type="first_error", line_ids=[1], description="first error")]


# ── describe_refusal: one sentence per gate outcome ──────────────────


def test_too_few_lines_for_plaintext() -> None:
    """The ticket's example: short log, says what it found and what it needs."""
    lines = [_line(1), _line(2, "ERROR"), _line(3, "ERROR"), _line(4, "WARN")]
    status, stats = check_refuse_gate(lines, ANOMALY)

    msg = describe_refusal(status, stats)

    assert status == "not_enough_signal"
    assert msg == ("Not enough signal: 4 lines, 2 errors, 1 warning. "
                   "Need at least 15 lines; try a longer time window.")


def test_ci_logs_need_fewer_lines() -> None:
    lines = [_line(i, fmt="pytest") for i in range(1, 5)]
    status, stats = check_refuse_gate(lines, ANOMALY)

    assert stats["min_lines"] == 5
    assert "Need at least 5 lines" in describe_refusal(status, stats)


def test_almost_empty_log() -> None:
    status, stats = check_refuse_gate([_line(1)], ANOMALY)

    assert describe_refusal(status, stats) == "Not enough signal: only 1 line. Need at least 3 lines."


def test_healthy_log() -> None:
    status, stats = check_refuse_gate([_line(i) for i in range(1, 31)], [])

    assert status == "nothing_unusual"
    assert describe_refusal(status, stats).startswith("Nothing unusual in 30 lines:")


def test_unparseable_log() -> None:
    """Long enough, but mostly not log lines and no errors: probably the wrong file."""
    raw = [LogLine(line_id=i, original_text="x", redacted_text="x", level="INFO",
                   message="x", source_format="plaintext") for i in range(1, 101)]
    status, stats = check_refuse_gate(raw, ANOMALY)

    msg = describe_refusal(status, stats)

    assert status == "not_enough_signal"
    assert "only 0 of 100 lines look like log entries" in msg
    assert "right file" in msg


def test_message_never_contains_raw_stats() -> None:
    """The old bug: a Python dict in the user-facing text."""
    lines = [_line(1), _line(2), _line(3)]
    status, stats = check_refuse_gate(lines, ANOMALY)

    msg = describe_refusal(status, stats)

    assert "{" not in msg and "total_lines" not in msg


# ── Renderers ────────────────────────────────────────────────────────

REASON = "Not enough signal: 4 lines, 2 errors, 1 warning. Need at least 15 lines; try a longer time window."


def test_terminal_shows_full_refusal_reason() -> None:
    output = render_terminal(FinalSummary(status="not_enough_signal", refusal_reason=REASON))

    flat = " ".join(part.strip() for part in output.splitlines())
    assert "4 lines, 2 errors, 1 warning" in flat
    assert "try a longer time window." in flat           # end of message not cut off
    assert "..." not in output
    assert all(len(line) <= 80 for line in output.splitlines())


def test_json_shows_full_refusal_reason() -> None:
    data = json.loads(render_json(FinalSummary(status="not_enough_signal", refusal_reason=REASON)))

    assert data["verdict"] == REASON


def test_rejected_llm_claim_is_not_shown() -> None:
    """not_enough_signal from the citation validator keeps the generic sentence."""
    summary = FinalSummary(status="not_enough_signal", verdict="Aliens hacked the database")

    assert format_verdict(summary) == "Not enough signal to determine a cause."
    assert "Aliens" not in render_terminal(summary)
    assert "Aliens" not in render_json(summary)


def test_long_diagnosis_verdict_wraps_and_keeps_confidence() -> None:
    """Wrapping instead of truncating keeps the confidence at the end visible."""
    cause = "the payment service exhausted its database connection pool after a deploy"
    summary = FinalSummary(status="ok", hypotheses=[
        Hypothesis(cause=cause, evidence_type="direct", confidence="high", citations=[]),
    ])

    output = render_terminal(summary)
    flat = " ".join(part.strip() for part in output.splitlines())

    assert "confidence: high" in flat
    assert all(len(line) <= 80 for line in output.splitlines())


# ── End to end through the CLI ───────────────────────────────────────

SHORT_LOG = "\n".join([
    "2024-01-01T10:00:00Z INFO start",
    "2024-01-01T10:00:01Z ERROR db down",
    "2024-01-01T10:00:02Z ERROR db down again",
    "2024-01-01T10:00:03Z WARN retrying",
])


@pytest.mark.parametrize("argv", [[], ["--json"]])
def test_cli_short_log_explains_refusal(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(SHORT_LOG))

    assert main(argv) == 0

    out = capsys.readouterr().out
    flat = " ".join(part.strip() for part in out.splitlines())
    assert "4 lines, 2 errors, 1 warning" in flat
    assert "Need at least 15 lines" in flat
    assert "total_lines" not in out