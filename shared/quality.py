"""Output quality validation rules (Sprint 5, Week 9).

Catches three classes of low-quality or invalid worker outputs before they
are accepted into downstream tasks or final deliverables:
1. Empty output (None, blank, or whitespace-only)
2. Too short output (below task-type minimum character threshold)
3. Wrong type / format output (e.g. non-JSON for review, non-code/HTML error
   page for code tasks, or missing Markdown structure for documentation)
"""

from dataclasses import dataclass
import json
import re

from pydantic import ValidationError

from shared.schemas import ReviewOutput, TaskType


DEFAULT_MIN_OUTPUT_LENGTH: dict[TaskType, int] = {
    TaskType.REQUIREMENTS: 40,
    TaskType.FRONTEND: 30,
    TaskType.BACKEND: 30,
    TaskType.DATABASE: 25,
    TaskType.TESTING: 30,
    TaskType.INTEGRATION: 30,
    TaskType.DOCUMENTATION: 50,
    TaskType.REVIEW: 15,
}

_CODE_TASK_TYPES: set[TaskType] = {
    TaskType.FRONTEND,
    TaskType.BACKEND,
    TaskType.DATABASE,
    TaskType.TESTING,
    TaskType.INTEGRATION,
}

_CODE_INDICATORS = re.compile(
    r"(=== FILE:|```|def |class |function |const |let |var |import |from |SELECT |CREATE TABLE|INSERT INTO|<html>|<div|router\.|app\.|@app\.|async def |public |private |#include)",
    re.IGNORECASE,
)

_HTML_ERROR_PAGE = re.compile(r"^\s*<!doctype html>|^\s*<html[\s>]", re.IGNORECASE)


@dataclass(frozen=True)
class QualityCheckResult:
    valid: bool
    category: str | None = None  # "empty_output" | "too_short" | "wrong_type"
    reason: str | None = None
    normalized_output: str | None = None


def validate_task_output(
    task_type: TaskType,
    output: str | None,
    *,
    min_lengths: dict[TaskType, int] | None = None,
    enforce_type_format: bool = True,
) -> QualityCheckResult:
    """Validate a worker task output against empty, too-short, and wrong-type rules."""
    # 1. Empty check
    if output is None or not str(output).strip():
        return QualityCheckResult(
            valid=False,
            category="empty_output",
            reason="Output is empty or contains only whitespace.",
        )

    cleaned = str(output).strip()

    # 2. Review JSON type check (strictly requires ReviewOutput JSON schema)
    if task_type == TaskType.REVIEW:
        candidate = cleaned
        if candidate.startswith("```"):
            lines = candidate.splitlines()
            if len(lines) >= 3:
                candidate = "\n".join(lines[1:-1]).strip()
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError as exc:
            return QualityCheckResult(
                valid=False,
                category="wrong_type",
                reason=f"Review output must be valid JSON: {exc}",
            )
        if not isinstance(data, dict):
            return QualityCheckResult(
                valid=False,
                category="wrong_type",
                reason="Review output JSON must be an object with 'decision' and 'reason'.",
            )
        try:
            validated = ReviewOutput.model_validate(data)
        except ValidationError as exc:
            return QualityCheckResult(
                valid=False,
                category="wrong_type",
                reason=f"Review output failed schema validation: {exc}",
            )
        return QualityCheckResult(
            valid=True,
            normalized_output=validated.model_dump_json(),
        )

    # 3. Minimum length check (too short)
    thresholds = min_lengths if min_lengths is not None else DEFAULT_MIN_OUTPUT_LENGTH
    min_len = thresholds.get(task_type, 20)
    if len(cleaned) < min_len:
        return QualityCheckResult(
            valid=False,
            category="too_short",
            reason=f"Output length ({len(cleaned)} chars) is below minimum threshold ({min_len} chars) for '{task_type}'.",
        )

    # 4. Wrong type / format check
    if enforce_type_format:
        if task_type in _CODE_TASK_TYPES:
            # Guard against HTML error pages on non-frontend code tasks
            if task_type != TaskType.FRONTEND and _HTML_ERROR_PAGE.search(cleaned):
                return QualityCheckResult(
                    valid=False,
                    category="wrong_type",
                    reason=f"Expected code artifact for '{task_type}', but received an HTML document.",
                )
            if not _CODE_INDICATORS.search(cleaned):
                return QualityCheckResult(
                    valid=False,
                    category="wrong_type",
                    reason=f"Output for '{task_type}' does not contain recognizable code or file markers.",
                )
        elif task_type == TaskType.DOCUMENTATION:
            has_markdown = (
                "=== FILE:" in cleaned
                or bool(re.search(r"(^|\n)#+\s+\S", cleaned))
                or "```" in cleaned
                or bool(re.search(r"(^|\n)[-*]\s+\S", cleaned))
            )
            if not has_markdown:
                return QualityCheckResult(
                    valid=False,
                    category="wrong_type",
                    reason="Documentation output must contain Markdown headings, lists, code blocks, or file markers.",
                )
        elif task_type == TaskType.REQUIREMENTS:
            # Requirements output should not be raw binary/JSON error or pure code dump without text
            if cleaned.startswith("{") and '"error"' in cleaned.lower():
                return QualityCheckResult(
                    valid=False,
                    category="wrong_type",
                    reason="Requirements output contains an error object instead of specification text.",
                )

    return QualityCheckResult(valid=True, normalized_output=output)
