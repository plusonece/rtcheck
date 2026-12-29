from __future__ import annotations

from copy import deepcopy

from rtcheck.build_info import calculate_engine_build_id, read_runtime_manifest
from rtcheck.model_support import MODEL_CATALOG_REVISION, MODEL_CATALOG_SHA256


def test_model_catalog_revision_is_validated_and_changes_engine_identity() -> None:
    manifest = read_runtime_manifest()
    assert manifest["command_model_catalog_revision"] == MODEL_CATALOG_REVISION
    assert manifest["command_model_catalog_sha256"] == MODEL_CATALOG_SHA256

    revised_manifest = deepcopy(manifest)
    revised_manifest["command_model_catalog_revision"] += 1

    assert calculate_engine_build_id(revised_manifest) != calculate_engine_build_id(
        manifest
    )
