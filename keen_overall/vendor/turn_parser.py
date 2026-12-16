"""Turn parser of the ReToolSQL agent.

Verbatim slice (lines 166-383: ProtocolError .. parse_assistant_turn) of
upstream/train_prompt/test_retoolsql_prompt.py. Only the three imports below are added. The rest of that
file is a test harness (it includes an LLM client) and is not part of the submission.
"""

from __future__ import annotations

import re

import prompt_builder as PB  # noqa: E402  (vendored)
import sqlite_tools as st  # noqa: E402  (vendored)


class ProtocolError(Exception):
    """The assistant turn violated the required turn protocol."""


_TAG = lambda name: re.compile(rf"<{name}>\s*(.*?)\s*</{name}>", re.S)


def _block(text: str, name: str) -> str | None:
    """Return one annotation block, tolerating a mismatched closing tag.

    Models occasionally close `<relevant_tables>` with `</relevant_columns>`.
    The content is still unambiguous because the next opening tag bounds it, so
    accept any closing tag or the next known opening tag as the terminator.
    """
    strict = _TAG(name).search(text)
    if strict:
        return strict.group(1)
    opened = re.search(rf"<{name}>", text)
    if not opened:
        return None
    start = opened.end()
    ends = [
        match.start()
        for pattern in (
            rf"</{name}>",
            r"</relevant_tables>",
            r"</relevant_columns>",
            r"</final_answer>",
            r"<relevant_tables>",
            r"<relevant_columns>",
            r"<final_answer>",
        )
        for match in re.finditer(pattern, text[start:])
    ]
    if not ends:
        return text[start:]
    return text[start : start + min(ends)]


_ANNOTATION_END = re.compile(
    r"</relevant_tables>|</relevant_columns>|</final_answer>"
    r"|<relevant_tables>|<relevant_columns>|<final_answer>"
)


def _annotation_blocks(text: str) -> tuple[str | None, str | None, list[str]]:
    """Parse the two annotation blocks, recovering from malformed tags.

    Two shapes appear in real runs and are accepted as recoverable:

    1. the tables block is closed with ``</relevant_columns>``;
    2. the ``<relevant_columns>`` opening tag is missing, leaving its content
       between two closing tags.

    Both are unambiguous from the tag sequence, so they are parsed with a
    warning rather than discarding an otherwise complete final answer.
    """

    warnings: list[str] = []
    strict_tables = _TAG("relevant_tables").search(text)
    strict_columns = _TAG("relevant_columns").search(text)
    if strict_tables and strict_columns:
        return strict_tables.group(1), strict_columns.group(1), warnings

    open_tables = re.search(r"<relevant_tables>", text)
    if not open_tables:
        return None, None, warnings

    start = open_tables.end()
    end = _ANNOTATION_END.search(text, start)
    if not end:
        return None, None, warnings
    tables = text[start : end.start()]

    rest = end.end()
    open_columns = re.search(r"<relevant_columns>", text[rest:])
    columns_start = rest + open_columns.end() if open_columns else rest
    columns_end = _ANNOTATION_END.search(text, columns_start)
    if not columns_end:
        return None, None, warnings
    columns = text[columns_start : columns_end.start()]

    warnings.append("recovered annotation blocks from malformed tags")
    return tables, columns, warnings


def _validate_arguments(name: str, arguments: dict) -> dict:
    """Check argument names and JSON types against the tool signature."""
    required, optional = st._TOOL_SIGNATURES.get(name, ({}, {}))
    allowed = set(required) | set(optional)
    extra = sorted(set(arguments) - allowed)
    if extra:
        raise ProtocolError(f"unknown argument(s) {extra} for {name}")
    missing = sorted(set(required) - set(arguments))
    if missing:
        raise ProtocolError(f"missing required argument(s) {missing} for {name}")
    for key, value in arguments.items():
        expected = required.get(key, optional.get(key))
        if expected is int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ProtocolError(f"argument {key!r} of {name} must be an integer")
        elif expected is str:
            if not isinstance(value, str):
                raise ProtocolError(f"argument {key!r} of {name} must be a string")
        elif isinstance(expected, tuple):
            if isinstance(value, list):
                if not all(isinstance(item, str) for item in value):
                    raise ProtocolError(
                        f"argument {key!r} of {name} must be a list of strings"
                    )
            elif isinstance(value, str):
                pass
            else:
                raise ProtocolError(
                    f"argument {key!r} of {name} must be a list or a string"
                )
    return arguments


def _parse_tool_call_body(body: str, repairs: list[str] | None = None,
                          repair_unclosed_function: bool = True) -> tuple[str, dict]:
    """Parse a tool-call body; accepts Qwen XML and legacy v1 JSON."""

    try:
        return PB.parse_tool_call_body(
            body, st._TOOL_SIGNATURES, repairs=repairs,
            repair_unclosed_function=repair_unclosed_function,
        )
    except PB.ToolCallParseError as exc:
        raise ProtocolError(str(exc)) from exc


_VERIFIED_CALL = re.compile(r"Verified call:\s*(\d+)", re.I)


def parse_assistant_turn(text: str, *, require_final_scratch_pad: bool = True,
                         require_tool_scratch_pad: bool = True,
                         repair_unclosed_function: bool = True) -> dict:
    """Parse one assistant turn per section 3 of the prompt.

    Returns one of:
      {"action": "tool_call", "name": ..., "arguments": {...}, "scratch_pad": ...}
      {"action": "final_answer", "tables": [...], "columns": [...], "sql": ...,
       "scratch_pad": ..., "warnings": [...]}
    Raises ProtocolError on any violation.

    ``require_*_scratch_pad=False`` downgrades a missing <scratch_pad> on that
    kind of turn from a hard error to a recorded warning. Reasoning-API models
    sometimes keep the plan in their hidden reasoning channel and emit only the
    action; that should not abort an otherwise valid episode.
    """
    if "<observation>" in text:
        raise ProtocolError("assistant must not emit <observation> (the environment does)")

    warnings: list[str] = []
    m_scratch = _TAG("scratch_pad").search(text)
    is_final = _TAG("final_answer").search(text) is not None
    allow_missing = (
        (is_final and not require_final_scratch_pad)
        or (not is_final and not require_tool_scratch_pad)
    )
    if not m_scratch and not allow_missing:
        raise ProtocolError("turn is missing a bounded <scratch_pad>")
    if not m_scratch and allow_missing:
        warnings.append(
            ("final-answer" if is_final else "tool-call") + " turn omitted <scratch_pad>"
        )
    scratch = m_scratch.group(1) if m_scratch else ""

    tool_blocks = _TAG("tool_call").findall(text)
    has_final = _TAG("final_answer").search(text) is not None

    if tool_blocks and has_final:
        raise ProtocolError("turn must not contain both a tool call and a final answer")
    if len(tool_blocks) > 1:
        raise ProtocolError(f"turn emitted {len(tool_blocks)} tool calls; exactly one per turn")

    if tool_blocks:
        repairs: list[str] = []
        name, arguments = _parse_tool_call_body(
            tool_blocks[0], repairs, repair_unclosed_function
        )
        warnings.extend(f"tool-call repair: {item}" for item in repairs)
        return {
            "action": "tool_call",
            "name": name,
            "arguments": arguments,
            "scratch_pad": scratch,
            "warnings": warnings,
            "repairs": repairs,
        }

    if has_final:
        tables_block, columns_block, annotation_warnings = _annotation_blocks(text)
        m_sql = _TAG("final_answer").search(text)
        if tables_block is None or columns_block is None or m_sql is None:
            raise ProtocolError(
                "final-answer turn needs <relevant_tables>, <relevant_columns>, <final_answer>"
            )
        warnings.extend(annotation_warnings)
        split = lambda block: [x.strip() for x in re.split(r"[,\n]", block) if x.strip()]
        verified = _VERIFIED_CALL.search(scratch)
        verified_call = int(verified.group(1)) if verified else None
        if verified_call is None:
            warnings.append("final-answer turn omitted 'Verified call: k'")
        return {
            "action": "final_answer",
            "tables": split(tables_block),
            "columns": split(columns_block),
            "sql": m_sql.group(1).strip(),
            "scratch_pad": scratch,
            "verified_call": verified_call,
            "warnings": warnings,
        }

    raise ProtocolError("turn has neither a tool call nor a final answer")


