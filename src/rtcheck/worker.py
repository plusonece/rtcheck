"""JSON Lines worker that owns one RT and JVM instance."""

from __future__ import annotations

import json
import sys
import traceback
from contextlib import redirect_stdout
from dataclasses import asdict
from pathlib import Path
from typing import TextIO

from rtcheck import __version__
from rtcheck.build_info import calculate_engine_build_id, verify_runtime_installation
from rtcheck.protocol import PROTOCOL_VERSION
from rtcheck.result import ScanResult


def main() -> int:
    protocol_output = sys.stdout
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

    for line in sys.stdin:
        try:
            message = json.loads(line)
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
                _error_message(request_id, "invalid_request", "invalid scan message"),
            )
            continue

        try:
            absolute_path = Path(message["absolute_path"])
            workspace = Path(message["workspace"])
            engine_options = message["engine_options"]
            if not isinstance(request_id, str) or not request_id:
                raise ValueError("scan message is missing a request_id")
            if not absolute_path.is_absolute() or not workspace.is_absolute():
                raise ValueError("scan paths must be absolute")
            if not isinstance(engine_options, dict):
                raise ValueError("engine_options must be an object")
            if engine_options.get("concretize", False):
                raise ValueError("file concretization is not available in this worker")
            with redirect_stdout(sys.stderr):
                result = adapter.analyze_file(absolute_path, workspace)
        except Exception as error:
            _write_message(
                protocol_output,
                _error_message(request_id, "scan_error", str(error)),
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


def _write_message(output: TextIO, message: dict[str, object]) -> None:
    output.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")))
    output.write("\n")
    output.flush()


if __name__ == "__main__":
    raise SystemExit(main())
