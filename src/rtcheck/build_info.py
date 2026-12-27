"""Read the packaged runtime identity without starting Java."""

from __future__ import annotations

import json
from importlib.resources import files
from typing import Any


def read_runtime_manifest() -> dict[str, Any]:
    """Load and validate the small, packaged runtime manifest."""
    resource = files("rtcheck").joinpath("runtime-manifest.json")
    manifest = json.loads(resource.read_text(encoding="utf-8"))

    if not isinstance(manifest, dict):
        raise ValueError("RTCheck runtime manifest must be a JSON object")
    if manifest.get("schema_version") != 1:
        raise ValueError("unsupported RTCheck runtime manifest version")

    rt = manifest.get("rt")
    profile = manifest.get("model_profile")
    runtime = manifest.get("runtime")
    resources = manifest.get("resources")
    if not all(
        isinstance(section, dict)
        for section in (rt, profile, runtime, resources)
    ):
        raise ValueError("RTCheck runtime manifest is missing a required section")
    if not all(rt.get(key) for key in ("version", "source", "revision")):
        raise ValueError("RTCheck runtime manifest is missing RT identity")
    if not profile.get("id") or not runtime.get("java_minimum"):
        raise ValueError("RTCheck runtime manifest is missing runtime requirements")
    jar_hash = resources.get("rt_automaton_jar_sha256")
    if (
        not isinstance(jar_hash, str)
        or len(jar_hash) != 64
        or any(character not in "0123456789abcdef" for character in jar_hash)
    ):
        raise ValueError("RTCheck runtime manifest has an invalid JAR checksum")

    return manifest


def format_runtime_version(tool_version: str) -> str:
    """Format static build identity without importing RT or JPype."""
    manifest = read_runtime_manifest()
    rt = manifest["rt"]
    runtime = manifest["runtime"]
    profile = manifest["model_profile"]
    return (
        f"rtcheck {tool_version} "
        f"(RT {rt['version']} @ {rt['revision'][:12]}, "
        f"model {profile['id']}, Java >= {runtime['java_minimum']})"
    )
