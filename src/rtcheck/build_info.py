"""Read the packaged runtime identity without starting Java."""

from __future__ import annotations

import hashlib
import json
from importlib import metadata
from importlib.resources import files
from typing import Any

from rtcheck.limits import (
    MAX_PROTOCOL_LINE_BYTES,
    MAX_SOURCE_BYTES,
    MAX_STDERR_CAPTURE_BYTES,
    MAX_STDERR_LINE_BYTES,
    MAX_MODEL_COVERAGE_RECORDS_PER_FILE,
    MAX_CONCRETIZED_FILE_BYTES,
)
from rtcheck.model_support import MODEL_CATALOG_REVISION, MODEL_CATALOG_SHA256


def read_runtime_manifest() -> dict[str, Any]:
    """Load and validate the small, packaged runtime manifest."""
    resource = files("rtcheck").joinpath("runtime-manifest.json")
    manifest = json.loads(resource.read_text(encoding="utf-8"))

    if not isinstance(manifest, dict):
        raise ValueError("RTCheck runtime manifest must be a JSON object")
    if manifest.get("schema_version") != 2:
        raise ValueError("unsupported RTCheck runtime manifest version")

    rt = manifest.get("rt")
    profile = manifest.get("model_profile")
    runtime = manifest.get("runtime")
    resources = manifest.get("resources")
    packaging = manifest.get("packaging")
    limits = manifest.get("limits")
    catalog_revision = manifest.get("command_model_catalog_revision")
    catalog_sha256 = manifest.get("command_model_catalog_sha256")
    if not all(
        isinstance(section, dict)
        for section in (rt, profile, runtime, resources, packaging, limits)
    ):
        raise ValueError("RTCheck runtime manifest is missing a required section")
    if not all(rt.get(key) for key in ("version", "source", "revision")):
        raise ValueError("RTCheck runtime manifest is missing RT identity")
    if not profile.get("id") or not runtime.get("java_minimum"):
        raise ValueError("RTCheck runtime manifest is missing runtime requirements")
    if type(catalog_revision) is not int or catalog_revision <= 0:
        raise ValueError("RTCheck runtime manifest has an invalid model catalog revision")
    if catalog_revision != MODEL_CATALOG_REVISION:
        raise ValueError("runtime manifest and command-model catalog revisions differ")
    if catalog_sha256 != MODEL_CATALOG_SHA256:
        raise ValueError("runtime manifest and command-model catalog hashes differ")
    heap_limit = runtime.get("java_heap_max_mb")
    if type(heap_limit) is not int or heap_limit <= 0:
        raise ValueError("RTCheck runtime manifest has an invalid JVM heap limit")
    if type(runtime.get("java_exit_on_out_of_memory")) is not bool:
        raise ValueError("RTCheck runtime manifest has an invalid JVM OOM policy")
    jar_hash = resources.get("rt_automaton_jar_sha256")
    if (
        not isinstance(jar_hash, str)
        or len(jar_hash) != 64
        or any(character not in "0123456789abcdef" for character in jar_hash)
    ):
        raise ValueError("RTCheck runtime manifest has an invalid JAR checksum")
    shasta = rt.get("shasta")
    if not isinstance(shasta, dict) or not all(
        shasta.get(key) for key in ("version", "source", "revision")
    ):
        raise ValueError("RTCheck runtime manifest is missing the Shasta identity")
    for key in (
        "dependency_lock_sha256",
        "rt_wheel_metadata_patch_sha256",
        "rt_source_archive_sha256",
        "shasta_source_archive_sha256",
    ):
        value = packaging.get(key)
        if (
            not isinstance(value, str)
            or len(value) != 64
            or any(character not in "0123456789abcdef" for character in value)
        ):
            raise ValueError(f"RTCheck runtime manifest has an invalid {key}")
    for key in (
        "source_bytes",
        "protocol_line_bytes",
        "stderr_line_bytes",
        "stderr_capture_bytes",
    ):
        value = limits.get(key)
        if type(value) is not int or value <= 0:
            raise ValueError(f"RTCheck runtime manifest has an invalid {key} limit")
    if limits != {
        "source_bytes": MAX_SOURCE_BYTES,
        "protocol_line_bytes": MAX_PROTOCOL_LINE_BYTES,
        "stderr_line_bytes": MAX_STDERR_LINE_BYTES,
        "stderr_capture_bytes": MAX_STDERR_CAPTURE_BYTES,
        "model_coverage_records_per_file": MAX_MODEL_COVERAGE_RECORDS_PER_FILE,
        "concretized_file_bytes": MAX_CONCRETIZED_FILE_BYTES,
    }:
        raise ValueError("runtime manifest and worker resource limits do not match")

    return manifest


def calculate_engine_build_id(manifest: dict[str, Any] | None = None) -> str:
    """Hash the immutable inputs that determine RT analysis behavior."""
    if manifest is None:
        manifest = read_runtime_manifest()

    identity = {
        "rt_version": manifest["rt"]["version"],
        "rt_revision": manifest["rt"]["revision"],
        "shasta_version": manifest["rt"]["shasta"]["version"],
        "shasta_revision": manifest["rt"]["shasta"]["revision"],
        "model_profile": manifest["model_profile"]["id"],
        "command_model_catalog_revision": manifest[
            "command_model_catalog_revision"
        ],
        "command_model_catalog_sha256": manifest["command_model_catalog_sha256"],
        "java_minimum": manifest["runtime"]["java_minimum"],
        "java_heap_max_mb": manifest["runtime"]["java_heap_max_mb"],
        "java_exit_on_out_of_memory": manifest["runtime"][
            "java_exit_on_out_of_memory"
        ],
        "automaton_jar_sha256": manifest["resources"][
            "rt_automaton_jar_sha256"
        ],
        "dependency_lock_sha256": manifest["packaging"]["dependency_lock_sha256"],
        "rt_wheel_metadata_patch_sha256": manifest["packaging"][
            "rt_wheel_metadata_patch_sha256"
        ],
        "rt_source_archive_sha256": manifest["packaging"][
            "rt_source_archive_sha256"
        ],
        "shasta_source_archive_sha256": manifest["packaging"][
            "shasta_source_archive_sha256"
        ],
        "limits": manifest["limits"],
    }
    canonical_identity = json.dumps(
        identity,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical_identity).hexdigest()


def verify_runtime_installation() -> dict[str, Any]:
    """Verify the installed RT distribution and its bundled automaton JAR."""
    manifest = read_runtime_manifest()
    installed_version = metadata.version(manifest["rt"]["distribution"])
    if installed_version != manifest["rt"]["version"]:
        raise RuntimeError(
            f"RT version mismatch: expected {manifest['rt']['version']}, "
            f"found {installed_version}"
        )

    jar = files("rt").joinpath("automaton.jar")
    if not jar.is_file():
        raise RuntimeError("the RT automaton JAR is missing")
    actual_hash = hashlib.sha256(jar.read_bytes()).hexdigest()
    expected_hash = manifest["resources"]["rt_automaton_jar_sha256"]
    if actual_hash != expected_hash:
        raise RuntimeError("the RT automaton JAR does not match the runtime manifest")
    return manifest


def format_runtime_version(tool_version: str) -> str:
    """Format static build identity without importing RT or JPype."""
    manifest = read_runtime_manifest()
    rt = manifest["rt"]
    runtime = manifest["runtime"]
    profile = manifest["model_profile"]
    build_id = calculate_engine_build_id(manifest)
    return (
        f"rtcheck {tool_version} "
        f"(RT {rt['version']} @ {rt['revision'][:12]}, "
        f"build {build_id[:12]}, model {profile['id']}, "
        f"Java >= {runtime['java_minimum']})"
    )
