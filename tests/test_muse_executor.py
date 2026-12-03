from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any

import pytest
from omnigent.inner.executor import (
    ExecutorConfig,
    ExecutorError,
    ReasoningChunk,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    TurnCancelled,
    TurnComplete,
)

from omnigent.community.harness.muse.inner import muse_executor as muse_executor_module
from omnigent.community.harness.muse.inner.muse_executor import (
    MuseApprovalChoice,
    MuseApprovalRequested,
    MuseEvent,
    MuseExecutor,
    MuseImageInput,
    MuseInputPart,
    MuseReasoningDelta,
    MuseTextDelta,
    MuseTextInput,
    MuseToolCall,
    MuseTransportError,
    MuseTurnFinished,
    MuseTurnStarted,
)


class FakeTransport:
    def __init__(self, events: list[MuseEvent | BaseException] | None = None) -> None:
        self.events = events or []
        self.starts: list[dict[str, Any]] = []
        self.turns: list[dict[str, Any]] = []
        self.decisions: list[tuple[str, str, str]] = []
        self.interrupts: list[tuple[str, str | None]] = []
        self.closed = False
        self.active_provider: str | None = None

    async def start_session(self, **kwargs: Any) -> str:
        self.starts.append(kwargs)
        return "session-1"

    async def run_turn(
        self,
        session_id: str,
        *,
        parts: Sequence[MuseInputPart],
        reasoning_effort: str | None,
    ) -> AsyncIterator[MuseEvent]:
        text = "\n".join(part.text for part in parts if isinstance(part, MuseTextInput))
        self.turns.append(
            {
                "session_id": session_id,
                "parts": list(parts),
                "text": text,
                "reasoning_effort": reasoning_effort,
            }
        )
        for event in self.events:
            if isinstance(event, BaseException):
                raise event
            yield event

    async def decide_approval(
        self, session_id: str, approval_id: str, choice_id: str
    ) -> None:
        self.decisions.append((session_id, approval_id, choice_id))

    async def interrupt_turn(self, session_id: str, turn_id: str | None) -> bool:
        self.interrupts.append((session_id, turn_id))
        return True

    async def close(self) -> None:
        self.closed = True


async def collect(executor: MuseExecutor, **kwargs: Any) -> list[object]:
    defaults = {
        "messages": [{"role": "user", "content": "hello"}],
        "tools": [],
        "system_prompt": "Follow the project instructions.",
    }
    defaults.update(kwargs)
    return [event async for event in executor.run_turn(**defaults)]


async def test_translates_streaming_text_reasoning_tools_and_usage() -> None:
    transport = FakeTransport(
        [
            MuseTurnStarted("turn-1"),
            MuseTextDelta("Hello "),
            MuseReasoningDelta("checking"),
            MuseToolCall("call-1", "shell", {"command": "pwd"}, "started"),
            MuseToolCall("call-1", "shell", {}, "completed", output="/tmp"),
            MuseTextDelta("world"),
            MuseTurnFinished(
                "turn-1",
                "completed",
                usage={"inputTokens": 4, "outputTokens": 2, "cachedTokens": 1},
            ),
        ]
    )
    events = await collect(MuseExecutor(lambda: transport, model="muse-large"))

    assert events == [
        TextChunk("Hello "),
        ReasoningChunk("checking", "reasoning_text"),
        ToolCallRequest(
            "shell",
            {"command": "pwd"},
            metadata={"call_id": "call-1", "internally_executed": True},
        ),
        ToolCallComplete(
            "shell",
            ToolCallStatus.SUCCESS,
            result="/tmp",
            metadata={"call_id": "call-1"},
        ),
        TextChunk("world"),
        TurnComplete(
            response="Hello world",
            usage={
                "input_tokens": 4,
                "output_tokens": 2,
                "total_tokens": 6,
                "cache_read_input_tokens": 1,
            },
        ),
    ]


@pytest.mark.parametrize(
    ("state", "status"),
    [
        ("failed", ToolCallStatus.ERROR),
        ("rejected", ToolCallStatus.BLOCKED),
        ("cancelled", ToolCallStatus.CANCELLED),
        ("timedOut", ToolCallStatus.ERROR),
    ],
)
async def test_maps_tool_terminal_states(state: str, status: ToolCallStatus) -> None:
    transport = FakeTransport(
        [
            MuseToolCall("c", "edit", {}, state, error="nope"),
            MuseTurnFinished("t", "completed"),
        ]
    )
    events = await collect(MuseExecutor(lambda: transport))
    complete = next(event for event in events if isinstance(event, ToolCallComplete))
    assert complete.status is status
    assert complete.error == "nope"


async def test_starts_once_injects_system_prompt_once_and_uses_latest_user_message() -> (
    None
):
    transport = FakeTransport([MuseTurnFinished("turn-1", "completed")])
    executor = MuseExecutor(lambda: transport, cwd="/workspace", model="model-a")

    await collect(executor)
    await collect(
        executor,
        messages=[
            {"role": "user", "content": "old"},
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": "new"},
        ],
        system_prompt="Do not repeat me.",
    )

    assert transport.starts == [
        {
            "workspace_root": "/workspace",
            "model": "model-a",
            "approval_mode": "onRequest",
        }
    ]
    assert transport.turns[0]["text"] == "Follow the project instructions.\n\nhello"
    assert transport.turns[1]["text"] == "new"


async def test_rejects_conflicting_per_turn_model_before_sending_prompt() -> None:
    transport = FakeTransport()
    events = await collect(
        MuseExecutor(lambda: transport, model="model-a"),
        config=ExecutorConfig(model="model-b"),
    )
    [error] = events
    assert isinstance(error, ExecutorError)
    assert "model-b" in error.message and "model-a" in error.message
    assert error.preserve_session is True
    assert transport.turns == []


async def test_rejects_invalid_per_turn_reasoning_effort_before_sending_prompt() -> (
    None
):
    transport = FakeTransport()
    events = await collect(
        MuseExecutor(lambda: transport),
        config=ExecutorConfig(extra={"reasoning_effort": "extreme"}),
    )

    [error] = events
    assert isinstance(error, ExecutorError)
    assert "reasoning_effort" in error.message
    assert "extreme" in error.message
    assert error.preserve_session is True
    assert transport.starts == []
    assert transport.turns == []


async def test_forwards_minimal_per_turn_reasoning_effort() -> None:
    transport = FakeTransport([MuseTurnFinished("turn-1", "completed")])

    await collect(
        MuseExecutor(lambda: transport),
        config=ExecutorConfig(extra={"reasoning_effort": "minimal"}),
    )

    assert transport.turns[0]["reasoning_effort"] == "minimal"


async def test_does_not_silently_apply_model_to_existing_default_session() -> None:
    transport = FakeTransport([MuseTurnFinished("turn-1", "completed")])
    executor = MuseExecutor(lambda: transport)
    await collect(executor)
    events = await collect(executor, config=ExecutorConfig(model="model-late"))
    assert len(transport.turns) == 1
    [error] = events
    assert isinstance(error, ExecutorError)
    assert "model-late" in error.message
    assert error.preserve_session is True


def _data_uri(media_type: str, payload: bytes) -> str:
    encoded = base64.b64encode(payload).decode("ascii")
    return f"data:{media_type};base64,{encoded}"


async def test_forwards_mixed_text_image_and_file_in_original_order() -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nfake-png"
    py_bytes = b"print('hello')\n"
    transport = FakeTransport([MuseTurnFinished("turn-1", "completed")])
    executor = MuseExecutor(lambda: transport)

    events = await collect(
        executor,
        system_prompt="System rules.",
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "Before image"},
                    {
                        "type": "input_image",
                        "image_url": _data_uri("image/png", png_bytes),
                    },
                    {"type": "input_text", "text": "Between attachments"},
                    {
                        "type": "input_file",
                        "filename": "/Users/alice/private/repo/app.py",
                        "file_data": _data_uri("text/x-python", py_bytes),
                    },
                    {"type": "input_text", "text": "After file"},
                ],
            }
        ],
    )

    assert isinstance(events[-1], TurnComplete)
    parts = transport.turns[0]["parts"]
    assert parts == [
        MuseTextInput("System rules.\n\nBefore image"),
        MuseImageInput("image/png", base64.b64encode(png_bytes).decode("ascii")),
        MuseTextInput("Between attachments"),
        MuseTextInput(
            '<attached_file name="app.py" media_type="text/x-python">\n'
            "print('hello')\n\n"
            "</attached_file>"
        ),
        MuseTextInput("After file"),
    ]
    assert "/Users/alice" not in parts[3].text
    assert "private/repo" not in parts[3].text


async def test_system_prompt_prepended_when_first_part_is_image() -> None:
    img_bytes = b"jpeg-bytes"
    transport = FakeTransport([MuseTurnFinished("turn-1", "completed")])
    executor = MuseExecutor(lambda: transport)

    events = await collect(
        executor,
        system_prompt="System rules.",
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_image",
                        "image_url": _data_uri("image/jpeg", img_bytes),
                    },
                    {"type": "input_text", "text": "Describe"},
                ],
            }
        ],
    )

    assert isinstance(events[-1], TurnComplete)
    assert transport.turns[0]["parts"] == [
        MuseTextInput("System rules."),
        MuseImageInput("image/jpeg", base64.b64encode(img_bytes).decode("ascii")),
        MuseTextInput("Describe"),
    ]


@pytest.mark.parametrize(
    ("raw_name", "expected_name"),
    [
        ("/etc/passwd", "passwd"),
        ("../../secret/notes.md", "notes.md"),
        (r"C:\Users\bob\docs\report.txt", "report.txt"),
        ("..", "attachment"),
        ("", "attachment"),
        (None, "attachment"),
        ('bad"<name>.txt', "bad__name_.txt"),
    ],
)
async def test_file_attachment_strips_filesystem_paths_from_filename(
    raw_name: object, expected_name: str
) -> None:
    transport = FakeTransport([MuseTurnFinished("turn-1", "completed")])
    events = await collect(
        MuseExecutor(lambda: transport),
        system_prompt="",
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_file",
                        "filename": raw_name,
                        "file_data": _data_uri("application/json", b'{"ok": true}'),
                    }
                ],
            }
        ],
    )

    assert isinstance(events[-1], TurnComplete)
    [part] = transport.turns[0]["parts"]
    assert isinstance(part, MuseTextInput)
    assert part.text.startswith(
        f'<attached_file name="{expected_name}" media_type="application/json">\n'
    )


@pytest.mark.parametrize(
    ("block", "expected_substring"),
    [
        (
            {"type": "file", "file_id": "file-1"},
            "Unsupported Muse attachment/content type: file",
        ),
        (
            {"type": "input_audio", "data": "abc"},
            "Unsupported Muse attachment/content type: input_audio",
        ),
        ({"type": "input_image"}, "missing a resolved 'image_url'"),
        (
            {"type": "input_image", "image_url": "https://example.com/a.png"},
            "base64 data URI",
        ),
        ({"type": "input_image", "image_url": "/tmp/a.png"}, "base64 data URI"),
        ({"type": "input_image", "image_url": "data:image/png"}, "missing ','"),
        ({"type": "input_image", "image_url": "data:image/png,raw"}, "base64-encoded"),
        (
            {"type": "input_image", "image_url": "data:image/png;base64,!!!"},
            "invalid base64",
        ),
        ({"type": "input_image", "image_url": "data:image/png;base64,"}, "empty"),
        (
            {"type": "input_image", "image_url": _data_uri("image/svg+xml", b"<svg/>")},
            "Unsupported image media type 'image/svg+xml'",
        ),
        ({"type": "input_file"}, "missing a resolved 'file_data'"),
        ({"type": "input_file", "file_data": "file:///etc/passwd"}, "base64 data URI"),
        (
            {
                "type": "input_file",
                "file_data": _data_uri("application/pdf", b"%PDF-1.4"),
            },
            "Unsupported file media type 'application/pdf'",
        ),
        (
            {"type": "input_file", "file_data": _data_uri("text/plain", b"\xff\xfe")},
            "not valid UTF-8",
        ),
        (
            {"type": "input_file", "file_data": _data_uri("text/plain", b"a\x00b")},
            "binary NUL",
        ),
    ],
)
async def test_rejects_malformed_and_unsupported_attachments_with_actionable_errors(
    block: dict[str, object], expected_substring: str
) -> None:
    transport = FakeTransport()
    [error] = await collect(
        MuseExecutor(lambda: transport),
        messages=[{"role": "user", "content": [block]}],
    )

    assert isinstance(error, ExecutorError)
    assert expected_substring in error.message
    assert error.preserve_session is True
    assert transport.starts == []
    assert transport.turns == []


async def test_enforces_per_attachment_and_total_size_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(muse_executor_module, "MAX_IMAGE_BYTES", 8)
    monkeypatch.setattr(muse_executor_module, "MAX_TEXT_FILE_BYTES", 6)
    monkeypatch.setattr(muse_executor_module, "MAX_TOTAL_ATTACHMENT_BYTES", 10)
    transport = FakeTransport()

    # Single image over per-image limit
    [img_err] = await collect(
        MuseExecutor(lambda: transport),
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_image",
                        "image_url": _data_uri("image/png", b"123456789"),
                    }
                ],
            }
        ],
    )
    assert isinstance(img_err, ExecutorError)
    assert "exceeds the 8 byte limit" in img_err.message
    assert img_err.preserve_session is True

    # Single file over per-file limit
    [file_err] = await collect(
        MuseExecutor(lambda: transport),
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_file",
                        "file_data": _data_uri("text/plain", b"1234567"),
                    }
                ],
            }
        ],
    )
    assert isinstance(file_err, ExecutorError)
    assert "exceeds the 6 byte limit" in file_err.message

    # Two individually valid images whose combined size exceeds total budget
    [total_err] = await collect(
        MuseExecutor(lambda: transport),
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_image",
                        "image_url": _data_uri("image/png", b"123456"),
                    },
                    {
                        "type": "input_image",
                        "image_url": _data_uri("image/png", b"123456"),
                    },
                ],
            }
        ],
    )
    assert isinstance(total_err, ExecutorError)
    assert "Total attachment size exceeds the 10 byte" in total_err.message
    assert transport.starts == []


@dataclass
class Verdict:
    action: str


async def test_policy_deny_resolves_approval_without_prompting() -> None:
    approval = MuseApprovalRequested(
        "approval-1",
        "shell",
        {"command": "rm file"},
        choices=(
            MuseApprovalChoice("allow-once", "Allow", "allow"),
            MuseApprovalChoice("deny", "Deny", "deny"),
        ),
    )
    transport = FakeTransport([approval, MuseTurnFinished("turn-1", "completed")])
    executor = MuseExecutor(lambda: transport)

    async def policy(phase: str, data: dict[str, Any]) -> Verdict:
        assert phase == "PHASE_TOOL_CALL"
        assert data == {"name": "shell", "arguments": {"command": "rm file"}}
        return Verdict("POLICY_ACTION_DENY")

    executor._policy_evaluator = policy
    await collect(executor)
    assert transport.decisions == [("session-1", "approval-1", "deny")]


async def test_policy_ask_uses_choice_elicitation_and_exact_offered_choice() -> None:
    approval = MuseApprovalRequested(
        "approval-1",
        "shell",
        {},
        choices=(
            MuseApprovalChoice("once", "Allow once", "allow"),
            MuseApprovalChoice("never", "Reject", "deny"),
        ),
    )
    transport = FakeTransport([approval, MuseTurnFinished("turn-1", "completed")])
    executor = MuseExecutor(lambda: transport)

    async def policy(*args: Any) -> Verdict:
        return Verdict("POLICY_ACTION_ASK")

    async def choose(name: str, args: dict[str, Any], labels: Sequence[str]) -> str:
        assert list(labels) == ["Allow once", "Reject"]
        return "Allow once"

    executor._policy_evaluator = policy
    executor._elicitation_choice_handler = choose
    await collect(executor)
    assert transport.decisions == [("session-1", "approval-1", "once")]


async def test_ask_without_elicitation_fails_closed() -> None:
    approval = MuseApprovalRequested(
        "approval-1",
        "shell",
        {},
        choices=(MuseApprovalChoice("deny", "Deny", "deny"),),
    )
    transport = FakeTransport([approval, MuseTurnFinished("turn-1", "completed")])
    executor = MuseExecutor(lambda: transport)

    async def policy(*args: Any) -> Verdict:
        return Verdict("POLICY_ACTION_ASK")

    executor._policy_evaluator = policy
    await collect(executor)
    assert transport.decisions == [("session-1", "approval-1", "deny")]


async def test_standalone_without_policy_or_elicitation_fails_closed() -> None:
    approval = MuseApprovalRequested(
        "approval-1",
        "shell",
        {},
        choices=(
            MuseApprovalChoice("once", "Allow once", "allow"),
            MuseApprovalChoice("never", "Deny", "deny"),
        ),
    )
    transport = FakeTransport([approval, MuseTurnFinished("turn-1", "completed")])
    executor = MuseExecutor(lambda: transport)

    await collect(executor)

    assert transport.decisions == [("session-1", "approval-1", "never")]


async def test_cancelled_and_failed_turns_are_terminal_events() -> None:
    cancelled = FakeTransport([MuseTurnFinished("t", "cancelled", error="stopped")])
    failed = FakeTransport(
        [MuseTurnFinished("t", "failed", error="host busy", retryable=True)]
    )
    assert await collect(MuseExecutor(lambda: cancelled)) == [TurnCancelled("stopped")]
    assert await collect(MuseExecutor(lambda: failed)) == [
        ExecutorError("host busy", retryable=True, preserve_session=True)
    ]


async def test_transport_failure_becomes_executor_error() -> None:
    transport = FakeTransport([MuseTransportError("host exited", retryable=True)])
    assert await collect(MuseExecutor(lambda: transport)) == [
        ExecutorError("Muse transport error: host exited", retryable=True)
    ]


async def test_stream_without_terminal_event_requires_session_teardown() -> None:
    transport = FakeTransport([MuseTextDelta("partial")])

    assert await collect(MuseExecutor(lambda: transport)) == [
        TextChunk("partial"),
        ExecutorError("Muse stream ended without a terminal turn event"),
    ]


async def test_idle_transport_failure_preserves_session() -> None:
    transport = FakeTransport(
        [MuseTransportError("turn rejected", preserve_session=True)]
    )
    assert await collect(MuseExecutor(lambda: transport)) == [
        ExecutorError("Muse transport error: turn rejected", preserve_session=True)
    ]


async def test_close_is_idempotent_and_completed_turn_is_not_interruptible() -> None:
    transport = FakeTransport(
        [
            MuseTurnStarted("turn-9"),
            MuseTextDelta("x"),
            MuseTurnFinished("turn-9", "completed"),
        ]
    )
    executor = MuseExecutor(lambda: transport)
    await collect(executor)
    assert await executor.interrupt_session("ignored") is False
    await executor.close_session("ignored")
    await executor.close()
    await executor.close()
    assert transport.interrupts == []
    assert transport.closed


async def test_interrupt_delegates_for_live_turn() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingTransport(FakeTransport):
        async def run_turn(
            self,
            session_id: str,
            *,
            parts: Sequence[MuseInputPart],
            reasoning_effort: str | None,
        ) -> AsyncIterator[MuseEvent]:
            yield MuseTurnStarted("turn-live")
            started.set()
            await release.wait()
            yield MuseTurnFinished("turn-live", "cancelled")

    transport = BlockingTransport()
    executor = MuseExecutor(lambda: transport)
    task = asyncio.create_task(collect(executor))
    await started.wait()
    assert await executor.interrupt_session("ignored") is True
    assert transport.interrupts == [("session-1", "turn-live")]
    release.set()
    await task


async def test_dead_transport_during_interrupt_clears_stale_session() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class DeadInterruptTransport(FakeTransport):
        async def run_turn(
            self,
            session_id: str,
            *,
            parts: Sequence[MuseInputPart],
            reasoning_effort: str | None,
        ) -> AsyncIterator[MuseEvent]:
            yield MuseTurnStarted("turn-live")
            started.set()
            await release.wait()
            raise MuseTransportError("host exited", retryable=True, transport_dead=True)

        async def interrupt_turn(self, session_id: str, turn_id: str | None) -> bool:
            raise MuseTransportError("host exited", retryable=True, transport_dead=True)

    transport = DeadInterruptTransport()
    executor = MuseExecutor(lambda: transport)
    task = asyncio.create_task(collect(executor))
    await started.wait()

    interrupted = await executor.interrupt_session("ignored")
    try:
        assert interrupted is False
        assert transport.closed is True
        assert executor._transport is None
        assert executor._session_id is None
        assert executor._needs_replay is True
    finally:
        release.set()
        await task


class FailFirstTurnTransport(FakeTransport):
    """Raises on the first run_turn (host dies mid-turn), succeeds afterward."""

    def __init__(self) -> None:
        super().__init__()
        self.turn_calls = 0

    async def run_turn(
        self,
        session_id: str,
        *,
        parts: Sequence[MuseInputPart],
        reasoning_effort: str | None,
    ) -> AsyncIterator[MuseEvent]:
        text = "\n".join(part.text for part in parts if isinstance(part, MuseTextInput))
        self.turns.append(
            {
                "session_id": session_id,
                "parts": list(parts),
                "text": text,
                "reasoning_effort": reasoning_effort,
            }
        )
        self.turn_calls += 1
        if self.turn_calls == 1:
            raise MuseTransportError("host died mid-turn")
        yield MuseTurnFinished("turn-2", "completed")


class FailStartTransport(FakeTransport):
    """start_session fails after the factory has spawned the host."""

    async def start_session(self, **kwargs: Any) -> str:
        self.starts.append(kwargs)
        raise MuseTransportError("handshake rejected")


async def test_system_prompt_resent_after_failed_first_turn() -> None:
    transport = FailFirstTurnTransport()
    executor = MuseExecutor(lambda: transport)

    first = await collect(executor)
    assert isinstance(first[0], ExecutorError)

    await collect(executor)

    # The first turn never reached the host, so the prompt must ride along again.
    assert transport.turns[0]["text"] == "Follow the project instructions.\n\nhello"
    assert transport.turns[1]["text"] == "Follow the project instructions.\n\nhello"


async def test_transport_closed_when_start_session_fails() -> None:
    transport = FailStartTransport()
    events = await collect(MuseExecutor(lambda: transport))

    [error] = events
    assert isinstance(error, ExecutorError)
    assert "startup failed" in error.message.lower()
    assert transport.closed is True


async def test_dead_transport_is_replaced_on_next_turn() -> None:
    dead = FakeTransport(
        [MuseTransportError("host exited", retryable=True, transport_dead=True)]
    )
    replacement = FakeTransport([MuseTurnFinished("turn-2", "completed")])
    transports = iter((dead, replacement))
    executor = MuseExecutor(lambda: next(transports))

    [error] = await collect(executor)
    assert isinstance(error, ExecutorError)
    assert dead.closed is True

    [complete] = await collect(
        executor,
        messages=[
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "follow-up"},
        ],
    )
    assert isinstance(complete, TurnComplete)
    assert replacement.starts == [
        {"workspace_root": None, "model": None, "approval_mode": "onRequest"}
    ]
    replay = replacement.turns[0]["text"]
    assert replay.startswith("Follow the project instructions.\n\n")
    assert "session restarted after its transport was lost" in replay
    assert json.loads(replay.rsplit("\n\n", 1)[-1]) == [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "follow-up"},
    ]


async def test_fresh_executor_replays_history_after_adapter_replacement() -> None:
    transport = FakeTransport([MuseTurnFinished("turn-1", "completed")])
    executor = MuseExecutor(lambda: transport)
    messages = [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "retry after replacement"},
    ]

    await collect(executor, messages=messages)

    replay = transport.turns[0]["text"]
    assert "session restarted after its transport was lost" in replay
    assert json.loads(replay.rsplit("\n\n", 1)[-1]) == messages


async def test_partial_output_before_transport_death_replays_on_next_retry() -> None:
    dead = FakeTransport(
        [
            MuseTextDelta("partial answer"),
            MuseTransportError("host exited", retryable=True, transport_dead=True),
        ]
    )
    replacement = FakeTransport([MuseTurnFinished("turn-2", "completed")])
    transports = iter((dead, replacement))
    executor = MuseExecutor(lambda: next(transports))

    assert await collect(executor) == [
        TextChunk("partial answer"),
        ExecutorError("Muse transport error: host exited", retryable=True),
    ]
    assert replacement.starts == []

    await collect(
        executor,
        messages=[
            {"role": "user", "content": "original question"},
            {"role": "assistant", "content": "confirmed prior answer"},
            {"role": "user", "content": "retry this turn"},
        ],
    )
    assert (
        "session restarted after its transport was lost" in replacement.turns[0]["text"]
    )


async def test_recovery_replay_preserves_valid_images_and_files() -> None:
    png_bytes = b"\x89PNG-replay"
    txt_bytes = b"alpha=1\n"
    dead = FakeTransport(
        [MuseTransportError("host exited", retryable=True, transport_dead=True)]
    )
    replacement = FakeTransport([MuseTurnFinished("turn-2", "completed")])
    transports = iter((dead, replacement))
    executor = MuseExecutor(lambda: next(transports))
    await collect(executor)

    events = await collect(
        executor,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "Inspect this screenshot"},
                    {
                        "type": "input_image",
                        "image_url": _data_uri("image/png", png_bytes),
                    },
                ],
            },
            {"role": "assistant", "content": "Looks good."},
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_file",
                        "filename": "/tmp/hidden/config.ini",
                        "file_data": _data_uri("text/plain", txt_bytes),
                    },
                    {"type": "input_text", "text": "Now check config"},
                ],
            },
        ],
    )

    assert isinstance(events[-1], TurnComplete)
    replayed_parts = replacement.turns[0]["parts"]
    assert len(replayed_parts) == 2
    assert isinstance(replayed_parts[0], MuseTextInput)
    assert replayed_parts[1] == MuseImageInput(
        "image/png", base64.b64encode(png_bytes).decode("ascii")
    )
    assert (
        "Image attachments referenced in the transcript follow"
        in replayed_parts[0].text
    )
    transcript = json.loads(replayed_parts[0].text.rsplit("\n\n", 1)[-1])
    assert transcript[0] == {
        "role": "user",
        "content": "Inspect this screenshot\n[image attachment #1: image/png]",
    }
    assert transcript[1] == {"role": "assistant", "content": "Looks good."}
    assert (
        '<attached_file name="config.ini" media_type="text/plain">'
        in transcript[2]["content"]
    )
    assert "/tmp/hidden" not in transcript[2]["content"]


async def test_recovery_rejects_malformed_attachments_in_replayed_history() -> None:
    dead = FakeTransport(
        [MuseTransportError("host exited", retryable=True, transport_dead=True)]
    )
    replacement = FakeTransport()
    transports = iter((dead, replacement))
    executor = MuseExecutor(lambda: next(transports))
    await collect(executor)

    [error] = await collect(
        executor,
        messages=[
            {
                "role": "user",
                "content": [{"type": "input_image", "image_url": "image"}],
            },
            {"role": "assistant", "content": "prior answer"},
            {"role": "user", "content": "follow-up"},
        ],
    )

    assert isinstance(error, ExecutorError)
    assert error.preserve_session is True
    assert "Cannot replay Muse session history" in error.message
    assert "base64 data URI" in error.message
    assert replacement.starts == []


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ([{"type": "input_text"}], "Malformed 'input_text'"),
        ([{"type": "custom_blob", "value": "data"}], "custom_blob"),
        (["untyped block"], "unknown"),
    ],
)
async def test_rejects_malformed_and_unknown_content_blocks(
    content: list[object], expected: str
) -> None:
    transport = FakeTransport()

    [error] = await collect(
        MuseExecutor(lambda: transport),
        messages=[{"role": "user", "content": content}],
    )

    assert isinstance(error, ExecutorError)
    assert expected in error.message
    assert transport.starts == []


async def test_healthy_session_ignores_attachments_in_prior_history() -> None:
    transport = FakeTransport([MuseTurnFinished("turn-1", "completed")])
    executor = MuseExecutor(lambda: transport)
    await collect(executor)

    events = await collect(
        executor,
        messages=[
            {
                "role": "user",
                "content": [{"type": "input_image", "image_url": "already-seen"}],
            },
            {"role": "assistant", "content": "prior answer"},
            {"role": "user", "content": "follow-up"},
        ],
    )

    assert isinstance(events[-1], TurnComplete)
    assert transport.turns[-1]["text"] == "follow-up"


async def test_tool_call_request_emitted_once_across_started_and_in_progress() -> None:
    transport = FakeTransport(
        [
            MuseToolCall("call-1", "shell", {"command": "pwd"}, "started"),
            MuseToolCall("call-1", "shell", {"command": "pwd"}, "inProgress"),
            MuseToolCall("call-1", "shell", {}, "completed", output="/tmp"),
            MuseTurnFinished("turn-1", "completed"),
        ]
    )
    events = await collect(MuseExecutor(lambda: transport))

    requests = [event for event in events if isinstance(event, ToolCallRequest)]
    completes = [event for event in events if isinstance(event, ToolCallComplete)]
    assert len(requests) == 1
    assert requests[0].metadata == {
        "call_id": "call-1",
        "internally_executed": True,
    }
    assert len(completes) == 1
    assert completes[0].status is ToolCallStatus.SUCCESS


async def test_ask_without_elicitation_allows_when_no_deny_offered() -> None:
    approval = MuseApprovalRequested(
        "approval-1",
        "shell",
        {},
        choices=(MuseApprovalChoice("only", "Allow", "allow"),),
    )
    transport = FakeTransport([approval, MuseTurnFinished("turn-1", "completed")])
    executor = MuseExecutor(lambda: transport)

    async def policy(*args: Any) -> Verdict:
        return Verdict("POLICY_ACTION_ASK")

    executor._policy_evaluator = policy
    await collect(executor)
    assert transport.decisions == [("session-1", "approval-1", "only")]


def test_declares_first_class_agent_loop_capabilities() -> None:
    executor = MuseExecutor(lambda: FakeTransport())
    assert executor.supports_streaming()
    assert executor.supports_tool_calling()
    assert executor.handles_tools_internally()


# ── Provider-aware authentication diagnostics (#13) ───────────────────────


async def test_auth_required_with_meta_provider() -> None:
    """Meta provider auth failure gets login hints."""
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error="authentication required",
                error_kind="authRequired",
                retryable=False,
            ),
        ]
    )
    executor = MuseExecutor(lambda: transport, provider="meta")
    events = await collect(executor)

    [error] = events
    assert isinstance(error, ExecutorError)
    assert error.message == (
        "Muse provider authentication failed (provider=meta, authRequired). "
        "Run `muse login` or `muse auth set`, or set META_API_KEY and add it "
        "to executor.config.env_passthrough."
    )
    assert error.retryable is False
    assert error.preserve_session is True


async def test_auth_required_with_echo_provider() -> None:
    """Echo provider (credential-free) does not suggest login."""
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error="authentication required",
                error_kind="authRequired",
                retryable=False,
            ),
        ]
    )
    executor = MuseExecutor(lambda: transport, provider="echo")
    events = await collect(executor)

    [error] = events
    assert isinstance(error, ExecutorError)
    assert error.message == (
        "Muse provider authentication failed (provider=echo, authRequired). "
        "Echo provider requires no credentials. Verify configuration and try again."
    )
    assert "muse login" not in error.message
    assert error.retryable is False
    assert error.preserve_session is True


async def test_auth_required_with_unknown_provider() -> None:
    """No provider configured defaults to generic message."""
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error="authentication required",
                error_kind="authRequired",
                retryable=False,
            ),
        ]
    )
    executor = MuseExecutor(lambda: transport, provider=None)
    events = await collect(executor)

    [error] = events
    assert isinstance(error, ExecutorError)
    assert error.message == (
        "Muse provider authentication failed (provider=unknown, authRequired). "
        "Check your Muse credentials and provider configuration."
    )
    assert error.retryable is False
    assert error.preserve_session is True


async def test_auth_required_preserves_session() -> None:
    """Auth failures preserve healthy session for retry after login."""
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error="no credentials",
                error_kind="authRequired",
                retryable=False,
            ),
        ]
    )
    executor = MuseExecutor(lambda: transport, provider="meta")
    events = await collect(executor)

    [error] = events
    assert isinstance(error, ExecutorError)
    assert error.preserve_session is True
    # Session should still be valid, so no cleanup should happen
    assert executor._session_id == "session-1"


async def test_non_auth_error_unchanged() -> None:
    """Non-auth errors pass through without special handling."""
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error="model not found",
                error_kind="modelError",
                retryable=True,
            ),
        ]
    )
    executor = MuseExecutor(lambda: transport, provider="meta")
    events = await collect(executor)

    [error] = events
    assert isinstance(error, ExecutorError)
    assert error.message == "model not found"
    assert "authentication failed" not in error.message
    assert error.retryable is True
    assert error.preserve_session is True


async def test_auth_error_sets_retryable_false_even_if_msp_says_true() -> None:
    """Auth errors are never retryable, even if MSP suggests otherwise."""
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error="auth failed",
                error_kind="authRequired",
                retryable=True,  # MSP might say true, but we override
            ),
        ]
    )
    executor = MuseExecutor(lambda: transport, provider="meta")
    events = await collect(executor)

    [error] = events
    assert isinstance(error, ExecutorError)
    assert error.retryable is False


async def test_auth_message_contains_exact_provider_name() -> None:
    """Message format is provider=<name>, <error code>."""
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error="logged out",
                error_kind="authRequired",
                retryable=False,
            ),
        ]
    )
    executor = MuseExecutor(lambda: transport, provider="meta")
    events = await collect(executor)

    [error] = events
    assert isinstance(error, ExecutorError)
    assert error.message.startswith(
        "Muse provider authentication failed (provider=meta, authRequired). "
    )


async def test_local_provider_auth_failure() -> None:
    """Local provider shows generic hint."""
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error="auth failed",
                error_kind="authRequired",
                retryable=False,
            ),
        ]
    )
    executor = MuseExecutor(lambda: transport, provider="local")
    events = await collect(executor)

    [error] = events
    assert isinstance(error, ExecutorError)
    assert error.message == (
        "Muse provider authentication failed (provider=local, authRequired). "
        "Check your Muse credentials and provider configuration."
    )


async def test_auth_required_with_missing_provider_metadata() -> None:
    """When provider is not configured, message uses 'unknown' provider.

    Neither a configured provider nor a session providerId is available.
    """
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error="no credentials",
                error_kind="authRequired",
                retryable=False,
            ),
        ]
    )
    executor = MuseExecutor(lambda: transport, provider=None)
    events = await collect(executor)

    [error] = events
    assert isinstance(error, ExecutorError)
    assert "provider=unknown" in error.message
    assert error.retryable is False
    assert error.preserve_session is True


async def test_dead_transport_during_turn_clears_session() -> None:
    """A transport that dies mid-turn is discarded rather than preserved.

    Contrasts with authRequired on a healthy transport, which keeps the session.
    """

    class DeadTransport(FakeTransport):
        async def run_turn(
            self,
            session_id: str,
            *,
            parts: Sequence[MuseInputPart],
            reasoning_effort: str | None,
        ) -> AsyncIterator[MuseEvent]:
            self.turns.append(
                {
                    "session_id": session_id,
                    "parts": list(parts),
                    "reasoning_effort": reasoning_effort,
                }
            )
            raise MuseTransportError(
                "host exited during turn",
                retryable=False,
                preserve_session=False,
                transport_dead=True,
            )
            # This yield is unreachable but satisfies type checker for async generator
            yield  # type: ignore

    executor = MuseExecutor(lambda: DeadTransport(), provider="meta")
    events = await collect(executor)

    [error] = events
    assert isinstance(error, ExecutorError)
    # Dead transport sets preserve_session=False from MuseTransportError
    assert error.preserve_session is False
    # Session should be cleared after dead transport
    assert executor._session_id is None


async def test_auth_error_on_live_transport_preserves_session() -> None:
    """Auth failures on healthy transport preserve session for retry.

    When we successfully receive a turn/completed notification with
    authRequired, the MSP connection is still healthy (since we received
    the full event), so we preserve the session for retry after login.
    """
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error="no credentials",
                error_kind="authRequired",
                retryable=False,
            ),
        ]
    )
    executor = MuseExecutor(lambda: transport, provider="meta")
    events = await collect(executor)

    [error] = events
    assert isinstance(error, ExecutorError)
    # Session preserved because transport successfully yielded the event
    assert error.preserve_session is True
    assert executor._session_id == "session-1"
    # Transport should still be available for next turn
    assert executor._transport is not None


async def test_auth_error_with_provider_mismatch() -> None:
    """When active provider differs from configured, message names both.

    This tests the case where Muse selected a different provider (e.g., 'echo')
    than what the harness is configured for (e.g., 'meta'). The message includes
    both provider names and guidance to check the configuration.
    """
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error="no credentials",
                error_kind="authRequired",
                retryable=False,
            ),
        ]
    )
    transport.active_provider = "echo"  # reported by session/start
    executor = MuseExecutor(lambda: transport, provider="meta")
    events = await collect(executor)

    [error] = events
    assert isinstance(error, ExecutorError)
    assert error.message == (
        "Muse provider authentication failed (provider=echo, authRequired). "
        "Muse used provider echo but the harness is configured for meta; check "
        "executor.config.provider / HARNESS_MUSE_PROVIDER and Muse's default provider."
    )
    assert "muse login" not in error.message
    assert error.retryable is False
    assert error.preserve_session is True


async def test_auth_error_uses_active_provider_when_unconfigured() -> None:
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error="no credentials",
                error_kind="authRequired",
            ),
        ]
    )
    transport.active_provider = "meta"
    executor = MuseExecutor(lambda: transport)
    [error] = await collect(executor)

    assert isinstance(error, ExecutorError)
    assert error.message.startswith(
        "Muse provider authentication failed (provider=meta, authRequired). Run `muse login`"
    )


async def test_auth_error_with_missing_active_provider_metadata() -> None:
    """When active provider is unknown but configured provider is known.

    This tests the case where session providerId is not available (None or missing)
    but the harness has a configured provider. Use configured provider in the message.
    """
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error="no credentials",
                error_kind="authRequired",
                retryable=False,
            ),
        ]
    )
    executor = MuseExecutor(lambda: transport, provider="meta")
    # _active_provider remains None (not captured from session)
    events = await collect(executor)

    [error] = events
    assert isinstance(error, ExecutorError)
    # Falls back to configured provider
    assert error.message.startswith(
        "Muse provider authentication failed (provider=meta, authRequired)."
    )


_FAKE_PROVIDER_KEY = "sk-proj-FakeKey0123456789"
_FAKE_META_KEY = "meta-test-credential-value"


async def test_failed_turn_error_text_is_redacted(monkeypatch) -> None:
    monkeypatch.setenv("META_API_KEY", _FAKE_META_KEY)
    transport = FakeTransport(
        [
            MuseTurnFinished(
                "turn-1",
                "failed",
                error=(
                    f"provider rejected key {_FAKE_PROVIDER_KEY}; "
                    f"Authorization: Bearer abc.def; env={_FAKE_META_KEY}"
                ),
                error_kind="providerError",
            ),
        ]
    )
    [error] = await collect(MuseExecutor(lambda: transport))

    assert isinstance(error, ExecutorError)
    assert _FAKE_PROVIDER_KEY not in error.message
    assert _FAKE_META_KEY not in error.message
    assert "abc.def" not in error.message
    assert error.message.startswith("provider rejected key [REDACTED]")


async def test_cancelled_reason_is_redacted() -> None:
    transport = FakeTransport(
        [MuseTurnFinished("turn-1", "cancelled", error=f"aborted {_FAKE_PROVIDER_KEY}")]
    )
    [event] = await collect(MuseExecutor(lambda: transport))

    assert isinstance(event, TurnCancelled)
    assert _FAKE_PROVIDER_KEY not in event.reason


async def test_tool_error_is_redacted_but_output_is_untouched() -> None:
    transport = FakeTransport(
        [
            MuseToolCall("c", "shell", {}, "started"),
            MuseToolCall(
                "c",
                "shell",
                {},
                "failed",
                output="key=value",
                error=f"curl failed: Bearer {_FAKE_PROVIDER_KEY}",
            ),
            MuseTurnFinished("turn-1", "completed"),
        ]
    )
    events = await collect(MuseExecutor(lambda: transport))

    [complete] = [event for event in events if isinstance(event, ToolCallComplete)]
    assert complete.error is not None
    assert _FAKE_PROVIDER_KEY not in complete.error
    assert complete.result == "key=value"


async def test_transport_and_startup_errors_are_redacted() -> None:
    class LeakyTransport(FakeTransport):
        async def run_turn(
            self,
            session_id: str,
            *,
            parts: Sequence[MuseInputPart],
            reasoning_effort: str | None,
        ) -> AsyncIterator[MuseEvent]:
            raise MuseTransportError(f"host said {_FAKE_PROVIDER_KEY}")
            yield  # pragma: no cover - makes this an async generator

    class LeakyStartTransport(FakeTransport):
        async def start_session(self, **kwargs: Any) -> str:
            raise RuntimeError(f"handshake echoed {_FAKE_PROVIDER_KEY}")

    for transport in (LeakyTransport(), LeakyStartTransport()):
        [error] = await collect(MuseExecutor(lambda transport=transport: transport))
        assert isinstance(error, ExecutorError)
        assert _FAKE_PROVIDER_KEY not in error.message
        assert "[REDACTED]" in error.message


async def test_redaction_leaves_ordinary_error_text_unchanged(monkeypatch) -> None:
    monkeypatch.delenv("META_API_KEY", raising=False)
    message = "model call failed: context window exceeded (status=400)"
    transport = FakeTransport([MuseTurnFinished("turn-1", "failed", error=message)])
    [error] = await collect(MuseExecutor(lambda: transport))

    assert isinstance(error, ExecutorError)
    assert error.message == message


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        ("stripe said sk_fake_51HxAbC123def", True),
        ("stripe said sk_fake_4eC39HqLyjWDarjt", True),
        ("publishable pk_fake_51HxAbC123def", True),
        ("constraint pk_orders_customer_id violated", False),
        ("task_1234567890 and risk_threshold_value", False),
        ("short sk_id here", False),
    ],
)
def test_underscore_prefixed_keys_need_a_digit(text: str, redacted: bool) -> None:
    from omnigent.community.harness.muse.inner.muse_executor import _redact

    result = _redact(text)
    assert ("[REDACTED]" in result) is redacted
    if not redacted:
        assert result == text


async def test_turn_failure_log_line_is_redacted(monkeypatch, caplog) -> None:
    monkeypatch.setenv("META_API_KEY", _FAKE_META_KEY)

    class CrashingTransport(FakeTransport):
        async def run_turn(
            self,
            session_id: str,
            *,
            parts: Sequence[MuseInputPart],
            reasoning_effort: str | None,
        ) -> AsyncIterator[MuseEvent]:
            raise RuntimeError(f"boom {_FAKE_META_KEY} sk_fake_51HxAbC123def")
            yield  # pragma: no cover - makes this an async generator

    with caplog.at_level("ERROR"):
        await collect(MuseExecutor(lambda: CrashingTransport()))

    [record] = [
        r for r in caplog.records if r.getMessage().startswith("Muse turn failed")
    ]
    logged = record.getMessage()
    assert "Traceback" in logged
    assert _FAKE_META_KEY not in logged
    assert "sk_fake_51HxAbC123def" not in logged
    assert record.exc_info is None


async def test_interrupt_failure_log_line_is_redacted(monkeypatch, caplog) -> None:
    monkeypatch.setenv("META_API_KEY", _FAKE_META_KEY)
    started = asyncio.Event()
    release = asyncio.Event()

    class LeakyInterruptTransport(FakeTransport):
        async def run_turn(
            self,
            session_id: str,
            *,
            parts: Sequence[MuseInputPart],
            reasoning_effort: str | None,
        ) -> AsyncIterator[MuseEvent]:
            yield MuseTurnStarted("turn-live")
            started.set()
            await release.wait()
            yield MuseTurnFinished("turn-live", "cancelled")

        async def interrupt_turn(self, session_id: str, turn_id: str | None) -> bool:
            raise RuntimeError(f"interrupt rejected {_FAKE_META_KEY}")

    executor = MuseExecutor(lambda: LeakyInterruptTransport())
    task = asyncio.create_task(collect(executor))
    await started.wait()
    try:
        with caplog.at_level("DEBUG"):
            assert await executor.interrupt_session("ignored") is False
    finally:
        release.set()
        await task

    [record] = [
        r for r in caplog.records if r.getMessage().startswith("Muse interrupt failed")
    ]
    assert _FAKE_META_KEY not in record.getMessage()
