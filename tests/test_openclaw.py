import json
from pathlib import Path

import pytest

from adapter_helpers import resolved, timeless
from cli_helpers import write_agent
from pratfall.adapters import openclaw
from pratfall.cli import main
from pratfall.errors import PratError
from pratfall.models import DecodedOutput, Options, ResultError, Usage


def openclaw_result(**changes: object) -> dict[str, object]:
    value: dict[str, object] = {
        "ok": True,
        "status": "ok",
        "final": "final answer",
        "payloads": [{"text": "final answer"}],
        "usage": {"input": 12, "output": 4, "total": 16},
    }
    value.update(changes)
    return value


def test_openclaw_builds_embedded_stdin_invocation() -> None:
    invocation = openclaw.build(
        resolved(
            "openclaw",
            Options(
                model="provider/model",
                effort="adaptive",
                timeout=42.5,
                native_args=("--isolated", "--code-mode", "code"),
            ),
        ),
        b"multi\nline",
    )
    assert invocation.argv == (
        "openclaw-wrapper",
        "native",
        "agent",
        "exec",
        "--json",
        "--message-file",
        "-",
        "--model",
        "provider/model",
        "--thinking",
        "adaptive",
        "--timeout",
        "43",
        "--isolated",
        "--code-mode",
        "code",
    )
    assert invocation.stdin == b"multi\nline"


@pytest.mark.parametrize(("timeout", "native"), [(0.25, "1"), (1e6, "1000000")])
def test_openclaw_serializes_native_timeout_as_ceiling_plain_integer(
    timeout: float, native: str
) -> None:
    invocation = openclaw.build(resolved("openclaw", Options(timeout=timeout)), b"prompt")
    assert invocation.argv[-2:] == ("--timeout", native)


def test_openclaw_explicit_fallback_requires_model() -> None:
    with pytest.raises(
        PratError,
        match=r"^OpenClaw native argument '--fallback': needs a model; set --model or model$",
    ):
        openclaw.validate(
            resolved("openclaw", Options(native_args=("--fallback", "provider/backup")))
        )


def test_openclaw_accepts_repeatable_fallback_with_model() -> None:
    arguments = ("--fallback", "provider/backup", "--fallback=provider/last")
    profile = resolved("openclaw", Options(model="provider/primary", native_args=arguments))
    openclaw.validate(profile)
    invocation = openclaw.build(profile, b"prompt")
    assert invocation.argv[-3:] == arguments


def test_openclaw_decodes_stable_success_envelope() -> None:
    decoded = openclaw.decode(
        json.dumps(
            openclaw_result(
                costUsd=0.0021,
                model="model",
                provider="provider",
                sessionId="session",
            )
        )
    )
    assert decoded.output == "final answer"
    assert decoded.usage == Usage(input_tokens=12, output_tokens=4)
    assert decoded.reported_models == ("provider/model",)
    assert decoded.cost_usd == 0.0021
    assert decoded.error is None


def test_openclaw_preserves_partial_final_on_provider_failure() -> None:
    decoded = openclaw.decode(
        json.dumps(
            openclaw_result(
                ok=False,
                status="error",
                final="safe partial",
                payloads=[{"text": "safe partial"}],
                error={"message": "provider unavailable", "kind": "model_error"},
            )
        )
    )
    assert decoded.output == "safe partial"
    assert decoded.usage == Usage(input_tokens=12, output_tokens=4)
    assert decoded.error == ResultError("provider_error", "provider unavailable")


def test_openclaw_explicit_error_overrides_contradictory_success_and_malformed_usage() -> None:
    decoded = openclaw.decode(
        json.dumps(
            openclaw_result(
                final="safe final",
                usage={"input": 1},
                error={"message": "provider unavailable", "kind": "model_error"},
            )
        )
    )
    assert decoded.output == "safe final"
    assert decoded.usage is None
    assert decoded.error == ResultError("provider_error", "provider unavailable")


def test_openclaw_error_payload_overrides_contradictory_success() -> None:
    decoded = openclaw.decode(
        json.dumps(
            openclaw_result(
                final="safe final",
                payloads=[
                    {"text": "safe final", "future": {"additive": True}},
                    {"text": "model failed", "isError": True},
                ],
            )
        )
    )
    assert decoded.output == "safe final"
    assert decoded.usage == Usage(input_tokens=12, output_tokens=4)
    assert decoded.error == ResultError("provider_error", "model failed")


def test_openclaw_error_object_that_repeats_final_keeps_the_answer() -> None:
    decoded = openclaw.decode(
        json.dumps(
            openclaw_result(
                ok=False,
                status="error",
                final="provider unavailable",
                error={"message": "provider unavailable", "kind": "model_error"},
            )
        )
    )
    assert decoded.output == "provider unavailable"
    assert decoded.error == ResultError("provider_error", "provider unavailable")


def test_openclaw_preserves_final_when_success_error_field_is_malformed() -> None:
    decoded = openclaw.decode(
        json.dumps(
            openclaw_result(
                final="safe final",
                error={"message": 3, "kind": "model_error"},
            )
        )
    )
    assert decoded.output == "safe final"
    assert decoded.usage == Usage(input_tokens=12, output_tokens=4)
    assert decoded.error == ResultError("protocol_error", "OpenClaw error is malformed")


def test_openclaw_provider_timeout_is_explicit() -> None:
    decoded = openclaw.decode(
        json.dumps(
            openclaw_result(
                ok=False,
                status="timeout",
                final="partial",
                error={"message": "deadline exceeded", "kind": "timeout"},
            )
        )
    )
    assert decoded.output == "partial"
    assert decoded.timed_out is True
    assert decoded.error == ResultError("timeout", "deadline exceeded")


def test_openclaw_omitted_usage_stays_unknown() -> None:
    value = openclaw_result()
    del value["usage"]
    decoded = openclaw.decode(json.dumps(value))
    assert decoded.usage is None
    assert decoded.error is None


def test_openclaw_model_without_provider_and_zero_cost_are_reported() -> None:
    decoded = openclaw.decode(json.dumps(openclaw_result(model="model", costUsd=0)))
    assert decoded.reported_models == ("model",)
    assert decoded.cost_usd == 0
    assert decoded.error is None


@pytest.mark.parametrize("provider", ["", 3])
def test_openclaw_malformed_provider_drops_model_but_preserves_cost(provider: object) -> None:
    decoded = openclaw.decode(
        json.dumps(openclaw_result(model="model", provider=provider, costUsd=0.25))
    )
    assert decoded.reported_models is None
    assert decoded.cost_usd == 0.25
    assert decoded.error == ResultError("protocol_error", "OpenClaw provider is malformed")


@pytest.mark.parametrize("model_value", [None, "missing"])
@pytest.mark.parametrize("provider", ["", 3])
def test_openclaw_validates_provider_without_a_model(model_value: object, provider: object) -> None:
    value = openclaw_result(model=model_value, provider=provider, costUsd=0.25)
    if model_value == "missing":
        del value["model"]
    decoded = openclaw.decode(json.dumps(value))
    assert decoded.reported_models is None
    assert decoded.cost_usd == 0.25
    assert decoded.error == ResultError("protocol_error", "OpenClaw provider is malformed")


@pytest.mark.parametrize("model_value", [None, "missing"])
@pytest.mark.parametrize("provider_value", [None, "missing"])
def test_openclaw_missing_accounting_identity_remains_unknown(
    model_value: object, provider_value: object
) -> None:
    value = openclaw_result(model=model_value, provider=provider_value)
    if model_value == "missing":
        del value["model"]
    if provider_value == "missing":
        del value["provider"]
    decoded = openclaw.decode(json.dumps(value))
    assert decoded.reported_models is None
    assert decoded.error is None


def test_openclaw_provider_failure_preserves_accounting_and_outranks_malformed_cost() -> None:
    decoded = openclaw.decode(
        json.dumps(
            openclaw_result(
                ok=False,
                status="error",
                model="model",
                provider="provider",
                costUsd=True,
                error={"message": "unavailable", "kind": "model_error"},
            )
        )
    )
    assert decoded.reported_models == ("provider/model",)
    assert decoded.cost_usd is None
    assert decoded.error == ResultError("provider_error", "unavailable")


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        (
            {"ok": False, "status": "timeout"},
            DecodedOutput(
                output="final answer",
                usage=Usage(input_tokens=12, output_tokens=4),
                error=ResultError(
                    "protocol_error", "OpenClaw failure envelope is missing an error"
                ),
            ),
        ),
        (
            {"ok": False, "status": "timeout", "error": {"message": 3, "kind": "timeout"}},
            DecodedOutput(
                output="final answer",
                usage=Usage(input_tokens=12, output_tokens=4),
                error=ResultError("protocol_error", "OpenClaw error is malformed"),
            ),
        ),
        (
            {"ok": False, "status": "error"},
            DecodedOutput(
                output="final answer",
                usage=Usage(input_tokens=12, output_tokens=4),
                error=ResultError(
                    "protocol_error", "OpenClaw failure envelope is missing an error"
                ),
            ),
        ),
        (
            {"usage": []},
            DecodedOutput(
                output="final answer",
                error=ResultError("protocol_error", "OpenClaw usage is malformed"),
            ),
        ),
        (
            {"error": "failed"},
            DecodedOutput(
                output="final answer",
                usage=Usage(input_tokens=12, output_tokens=4),
                error=ResultError("protocol_error", "OpenClaw error is malformed"),
            ),
        ),
        (
            {"payloads": [{"isError": True}]},
            DecodedOutput(
                output="final answer",
                usage=Usage(input_tokens=12, output_tokens=4),
                error=ResultError("provider_error", "OpenClaw reported an error payload"),
            ),
        ),
    ],
)
def test_openclaw_maps_failure_envelope_shapes(
    changes: dict[str, object], expected: DecodedOutput
) -> None:
    assert openclaw.decode(json.dumps(openclaw_result(**changes))) == expected


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "{",
        "[]",
        json.dumps({"future": True}),
        json.dumps(openclaw_result(status="future")),
        json.dumps(openclaw_result(status=[])),
        json.dumps(openclaw_result(status={})),
        json.dumps(openclaw_result(ok=False)),
        json.dumps(openclaw_result(final=None)),
        json.dumps(openclaw_result(payloads=None)),
        json.dumps(openclaw_result(payloads=[3])),
        json.dumps(openclaw_result(payloads=[{"text": 3}])),
        json.dumps(openclaw_result(payloads=[{"mediaUrl": 3}])),
        json.dumps(openclaw_result(payloads=[{"mediaUrls": ["image.png", 3]}])),
        json.dumps(openclaw_result(payloads=[{"isError": "yes"}])),
        json.dumps(openclaw_result(usage={"input": 1, "output": 2})),
        json.dumps(
            openclaw_result(
                ok=False,
                status="error",
                error={"message": 3, "kind": "model_error"},
            )
        ),
        json.dumps(openclaw_result()) + "\n" + json.dumps(openclaw_result()),
    ],
)
def test_openclaw_rejects_malformed_or_truncated_results(payload: str) -> None:
    decoded = openclaw.decode(payload)
    assert decoded.error is not None
    assert decoded.error.code == "protocol_error"


def _error_payload_agent(tmp_path: Path, final: str, native_exit: int = 0) -> Path:
    result = openclaw_result(
        ok=False,
        status="error",
        final=final,
        payloads=[{"text": "Rate limit reached", "isError": True}],
    )
    return write_agent(
        tmp_path,
        "openclaw",
        f"import json, sys\nprint(json.dumps({result!r}))\nsys.exit({native_exit})\n",
    )


@pytest.mark.parametrize(
    ("native_exit", "closing", "error"),
    [
        (
            0,
            "prat: OpenClaw reported an error after T; Rate limit reached\n",
            {"code": "provider_error", "message": "Rate limit reached"},
        ),
        (
            1,
            "prat: OpenClaw exited with status 1 after T; Rate limit reached\n",
            {"code": "native_exit", "message": "OpenClaw exited with status 1\nRate limit reached"},
        ),
    ],
)
def test_openclaw_error_payload_that_repeats_the_final_text_is_only_the_error(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    native_exit: int,
    closing: str,
    error: dict[str, str],
) -> None:
    config = _error_payload_agent(tmp_path, "Rate limit reached\n", native_exit)
    assert main(["claw", "prompt", "--config", str(config)]) == 1
    captured = capfd.readouterr()
    assert (captured.out, timeless(captured.err)) == ("", closing)
    assert main(["claw", "prompt", "--config", str(config), "--json"]) == 1
    payload = json.loads(capfd.readouterr().out)
    assert (payload["output"], payload["error"]) == ("", error)


def test_openclaw_error_payload_with_other_text_keeps_the_final_answer(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = _error_payload_agent(tmp_path, "partial answer")
    assert main(["claw", "prompt", "--config", str(config)]) == 1
    captured = capfd.readouterr()
    assert (captured.out, timeless(captured.err)) == (
        "partial answer\n",
        "prat: OpenClaw reported an error after T; Rate limit reached\n",
    )
    assert main(["claw", "prompt", "--config", str(config), "--json"]) == 1
    payload = json.loads(capfd.readouterr().out)
    assert (payload["output"], payload["error"]) == (
        "partial answer",
        {"code": "provider_error", "message": "Rate limit reached"},
    )


def test_openclaw_keeps_final_when_native_error_matches_final_alongside_payload_error() -> None:
    decoded = openclaw.decode(
        json.dumps(
            openclaw_result(
                ok=False,
                status="error",
                final="same text",
                payloads=[{"text": "other payload error", "isError": True}],
                error={"message": "same text", "kind": "model_error"},
            )
        )
    )
    assert decoded.output == "same text"
    assert decoded.error == ResultError("provider_error", "same text")


def test_openclaw_timeout_suppresses_output_when_payload_error_repeats_final() -> None:
    decoded = openclaw.decode(
        json.dumps(
            openclaw_result(
                ok=False,
                status="timeout",
                final="Rate limit reached\n",
                payloads=[{"text": "Rate limit reached", "isError": True}],
            )
        )
    )
    assert decoded.output == ""
    assert decoded.timed_out is True
    assert decoded.error == ResultError("timeout", "Rate limit reached")


@pytest.mark.parametrize(
    "changes",
    [
        {"ok": False, "status": "error", "error": {"message": "\ud800", "kind": "model_error"}},
        {"ok": False, "status": "error", "error": {"message": "", "kind": "\ud800"}},
        {
            "ok": False,
            "status": "error",
            "payloads": [{"text": "\ud800", "isError": True}],
        },
    ],
)
def test_openclaw_rejects_lone_surrogate_in_error_messages(changes: dict[str, object]) -> None:
    raw = json.dumps(openclaw_result(**changes), ensure_ascii=True)
    decoded = openclaw.decode(raw)
    assert decoded.error == ResultError(
        "output_encoding", "agent output contains invalid Unicode text"
    )
    json.dumps({"error": decoded.error.message}, ensure_ascii=False).encode("utf-8")
