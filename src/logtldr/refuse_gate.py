"""Refuse-to-guess gate."""

from logtldr.models import Anomaly, LogLine

# CI formats are naturally shorter than service logs
_CI_FORMATS = ("pytest", "docker", "npm", "json")


def _is_parseable(line: LogLine) -> bool:
    """A line is parseable if we extracted a timestamp, level, or it's a known strict format."""
    if line.timestamp is not None:
        return True
    if line.source_format in ("json", "pytest", "docker", "npm"):
        return True
    if line.level != "INFO":
        return True
    if line.message != line.original_text:
        return True
    return False


def check_refuse_gate(
    lines: list[LogLine], anomalies: list[Anomaly]
) -> tuple[str, dict[str, int]]:
    """Determine if we have enough signal to proceed.

    Returns a tuple of (status, statistics).
    """
    total_lines = len(lines)

    # Calculate statistics
    parseable_lines = sum(1 for line in lines if _is_parseable(line))
    error_count = sum(1 for line in lines if line.level in ("ERROR", "FATAL"))
    warning_count = sum(1 for line in lines if line.level == "WARN")

    is_ci = any(line.source_format in _CI_FORMATS for line in lines)
    min_lines = 5 if is_ci else 15

    stats = {
        "total_lines": total_lines,
        "parseable_lines": parseable_lines,
        "error_count": error_count,
        "warning_count": warning_count,
        "min_lines": min_lines,
    }

    # 1. Absolute minimum — need at least a few lines
    if total_lines < 3:
        return "not_enough_signal", stats

    # 2. Nothing unusual — no anomalies means healthy log, decide early
    if not anomalies:
        return "nothing_unusual", stats

    # 3. Too little data (line count) — but only gate the LLM path
    is_ci = any(line.source_format in _CI_FORMATS for line in lines)
    min_lines = 5 if is_ci else 15

    if total_lines < min_lines:
        return "not_enough_signal", stats

    # 4. Parseable check — skip if real errors exist (the signal is there)
    if error_count == 0 and warning_count == 0:
        if total_lines > 0 and (parseable_lines / total_lines) < 0.30:
            return "not_enough_signal", stats

    return "proceed", stats

def _count(n: int, word: str) -> str:
    """'1 error', '3 errors'."""
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def describe_refusal(status: str, stats: dict[str, int]) -> str:
    """Explain in one sentence why the gate stopped before the LLM (LT-54).

    Mirrors the checks in check_refuse_gate, in the same order.
    """
    total = stats.get("total_lines", 0)
    errors = stats.get("error_count", 0)
    warnings = stats.get("warning_count", 0)
    min_lines = stats.get("min_lines", 15)

    if status == "nothing_unusual":
        return (
            f"Nothing unusual in {_count(total, 'line')}: "
            "no new patterns, first-time errors or frequency spikes."
        )

    if total < 3:
        return f"Not enough signal: only {_count(total, 'line')}. Need at least 3 lines."

    if total < min_lines:
        return (
            f"Not enough signal: {_count(total, 'line')}, {_count(errors, 'error')}, "
            f"{_count(warnings, 'warning')}. Need at least {min_lines} lines; "
            "try a longer time window."
        )

    parseable = stats.get("parseable_lines", 0)
    return (
        f"Not enough signal: only {parseable} of {_count(total, 'line')} look like log entries, "
        "and none are errors or warnings. Is this the right file?"
    )