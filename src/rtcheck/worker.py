"""JSON Lines worker that owns one RT and JVM instance."""

from __future__ import annotations

import json
import sys
import traceback
from contextlib import redirect_stdout
from dataclasses import asdict
from pathlib import Path
from typing import BinaryIO

from rtcheck import __version__
from rtcheck.build_info import calculate_engine_build_id, verify_runtime_installation
from rtcheck.limits import MAX_PROTOCOL_LINE_BYTES
from rtcheck.protocol import PROTOCOL_VERSION
from rtcheck.result import ScanResult


def main() -> int:
    protocol_output = sys.stdout.buffer
    protocol_input = sys.stdin.buffer
    try:
        manifest = verify_runtime_installation()
        with redirect_stdout(sys.stderr):
            from rtcheck.rt_adapter import RTAdapter

            adapter = RTAdapter()
        import jpype

        java_version = jpype.getJVMVersion()
        if java_version[0] < manifest["runtime"]["java_minimum"]:
            raise RuntimeError("the active JVM is below the required Java version")
        _write_message(
            protocol_output,
            {
                "protocol_version": PROTOCOL_VERSION,
                "type": "ready",
                "tool_version": __version__,
                "rt_revision": manifest["rt"]["revision"],
                "engine_build_id": calculate_engine_build_id(manifest),
                "model_revision": manifest["rt"]["revision"],
                "model_profile": manifest["model_profile"]["id"],
                "java_version": ".".join(str(part) for part in java_version),
            },
        )
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 2

    while True:
        raw_line = protocol_input.readline(MAX_PROTOCOL_LINE_BYTES + 2)
        if not raw_line:
            break
        if not raw_line.endswith(b"\n"):
            code = (
                "resource_limit"
                if len(raw_line) > MAX_PROTOCOL_LINE_BYTES + 1
                else "protocol_error"
            )
            _write_message(
                protocol_output,
                _error_message(None, code, "worker input line is too large or truncated"),
            )
            return 2
        if len(raw_line) - 1 > MAX_PROTOCOL_LINE_BYTES:
            _write_message(
                protocol_output,
                _error_message(None, "resource_limit", "worker input line is too large"),
            )
            return 2
        try:
            message = json.loads(raw_line[:-1].decode("utf-8"))
        except (json.JSONDecodeError, UnicodeError) as error:
            _write_message(
                protocol_output,
                _error_message(None, "protocol_error", str(error)),
            )
            continue

        request_id = message.get("request_id") if isinstance(message, dict) else None
        if (
            not isinstance(message, dict)
            or message.get("protocol_version") != PROTOCOL_VERSION
            or message.get("type") != "scan"
        ):
            _write_message(
                protocol_output,
                _error_message(request_id, "protocol_error", "invalid scan message"),
            )
            continue

        try:
            absolute_path = Path(message["absolute_path"])
            workspace = Path(message["workspace"])
            engine_options = message["engine_options"]
        except (KeyError, TypeError, ValueError) as error:
            _write_message(
                protocol_output,
                _error_message(request_id, "invalid_request", str(error)),
            )
            continue
        if not isinstance(request_id, str) or not request_id:
            _write_message(
                protocol_output,
                _error_message(None, "invalid_request", "scan message is missing a request_id"),
            )
            continue
        if not absolute_path.is_absolute() or not workspace.is_absolute():
            _write_message(
                protocol_output,
                _error_message(request_id, "invalid_request", "scan paths must be absolute"),
            )
            continue
        if not isinstance(engine_options, dict):
            _write_message(
                protocol_output,
                _error_message(request_id, "invalid_request", "engine_options must be an object"),
            )
            continue
        concretize = engine_options.get("concretize", False)
        if type(concretize) is not bool:
            _write_message(
                protocol_output,
                _error_message(
                    request_id,
                    "invalid_request",
                    "engine_options.concretize must be a boolean",
                ),
            )
            continue

        try:
            with redirect_stdout(sys.stderr):
                result = adapter.analyze_file(
                    absolute_path,
                    workspace,
                    concretize=concretize,
                )
        except Exception as error:
            _write_message(
                protocol_output,
                _error_message(request_id, "engine_error", str(error)),
            )
            continue

        _write_message(
            protocol_output,
            {
                "protocol_version": PROTOCOL_VERSION,
                "type": "result",
                "request_id": request_id,
                "result": _serialize_result(result),
            },
        )

    return 0


def _serialize_result(result: ScanResult) -> dict[str, object]:
    serialized = asdict(result)
    serialized["status"] = result.status.value
    return serialized


def _error_message(
    request_id: object,
    code: str,
    message: str,
) -> dict[str, object]:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "type": "error",
        "request_id": request_id,
        "code": code,
        "message": message,
    }


def _write_message(output: BinaryIO, message: dict[str, object]) -> None:
    payload = json.dumps(
        message,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(payload) > MAX_PROTOCOL_LINE_BYTES:
        payload = json.dumps(
            _error_message(
                message.get("request_id"),
                "resource_limit",
                "worker response line is too large",
            ),
            separators=(",", ":"),
        ).encode("utf-8")
    output.write(payload + b"\n")
    output.flush()


if __name__ == "__main__":
    raise SystemExit(main())
