"""Reviewed RT command-model shapes for the initial support profile.

Literal values are classified but never retained in model-coverage records.
This keeps reports useful for auditing dispatch decisions without copying
potentially sensitive shell arguments into CI logs.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Literal

from rtcheck.result import ParsedOptionShape


MODEL_CATALOG_REVISION = 1
INVOCATION_SHAPE_SCHEMA_REVISION = 1


@dataclass(frozen=True)
class InvocationVariant:
    options: tuple[tuple[str, bool], ...]
    operand_shapes: tuple[str, ...]
    invocation_rule: str
    precision: Literal["exact", "approximate"]
    target_semantics: str
    precision_basis: str


@dataclass(frozen=True)
class ModelSpec:
    source: str
    source_sha256: str
    target_semantics: str
    invocation_rule: str
    precision_basis: str
    variants: tuple[InvocationVariant, ...] = ()


COMMAND_MODEL_SUPPORT: dict[str, ModelSpec] = {
    "cat": ModelSpec(
        source="rt_basic_yaml",
        source_sha256=(
            "add40fa4a054e63f39a453e576e8627476d07594f160b3b0e1f456530278b1cd"
        ),
        target_semantics=(
            "POSIX cat reading stdin as a byte stream; output should preserve "
            "the input stream"
        ),
        invocation_rule="No invocation shape is verified for the bundled cat model.",
        precision_basis=(
            "The bundled basic signature does not preserve stdin in its output "
            "transform, so it cannot support a streaming contract conclusion."
        ),
    ),
    "echo": ModelSpec(
        source="rt_extended_python",
        source_sha256=(
            "8c4ecb9b2223e9e86d245c3f5737fafaf15e035451730ce1c5de8067d21062ef"
        ),
        target_semantics=(
            "POSIX-style echo with no options and one portable ASCII operand; "
            "the terminating LF is omitted by the active model profile"
        ),
        invocation_rule=(
            "No options and exactly one operand that is either a portable ASCII "
            "literal or one simple $NAME/${NAME} reference."
        ),
        precision_basis=(
            "The RT EchoResolver constructs output from its first operand. The "
            "catalog guard limits calls to one portable operand and excludes "
            "echo option and backslash ambiguities."
        ),
        variants=(
            InvocationVariant(
                options=(),
                operand_shapes=("portable_ascii_literal",),
                invocation_rule=(
                    "No options; exactly one portable ASCII literal operand "
                    "without a leading dash or backslash."
                ),
                precision="exact",
                target_semantics=(
                    "POSIX-style echo of one portable ASCII literal under "
                    "LC_ALL=C; the terminating LF is omitted by the model profile"
                ),
                precision_basis=(
                    "EchoResolver emits a constant from its first operand. The "
                    "single-operand guard and fixed profile account for the "
                    "modeled output; the command's final LF is outside the profile."
                ),
            ),
            InvocationVariant(
                options=(),
                operand_shapes=("simple_shell_variable",),
                invocation_rule=(
                    "No options; exactly one simple $NAME or ${NAME} operand."
                ),
                precision="approximate",
                target_semantics=(
                    "POSIX-style echo of one shell variable under LC_ALL=C; the "
                    "terminating LF is omitted by the model profile"
                ),
                precision_basis=(
                    "The RT resolver substitutes a wildcard for an unannotated "
                    "variable. This is an over-approximation within the fixed "
                    "byte and record profile."
                ),
            ),
        ),
    ),
    "grep": ModelSpec(
        source="rt_extended_python",
        source_sha256=(
            "bb7173ee6728eb62ba84e7fa4f635e05470fe97302f13535a6e2d7d6a4c6e827"
        ),
        target_semantics=(
            "POSIX grep fixed-string matching on stdin; LF record separators "
            "are omitted by the active model profile"
        ),
        invocation_rule=(
            "Exactly -F and one portable ASCII literal pattern; stdin only, "
            "with no file operands or output-modifying options."
        ),
        precision_basis=(
            "The reviewed fixed-string resolver intersects the input language "
            "with the matching record language. Other options and operand "
            "shapes are not covered by this entry."
        ),
        variants=(
            InvocationVariant(
                options=(("-F", False),),
                operand_shapes=("portable_ascii_literal",),
                invocation_rule=(
                    "Exactly -F and one portable ASCII literal pattern; no file "
                    "operand or additional option."
                ),
                precision="approximate",
                target_semantics=(
                    "POSIX grep -F with one portable ASCII pattern on stdin "
                    "under LC_ALL=C, assuming text records without NUL; LF "
                    "separators are outside the profile"
                ),
                precision_basis=(
                    "GrepResolver uses fixed-string mode and intersects the input "
                    "language with .*pattern.*. The call has no file or output "
                    "modifiers, but the stream profile permits NUL and does not "
                    "prove POSIX text-record semantics."
                ),
            ),
        ),
    ),
}


def calculate_model_catalog_sha256() -> str:
    canonical = {
        "revision": MODEL_CATALOG_REVISION,
        "invocation_shape_schema_revision": INVOCATION_SHAPE_SCHEMA_REVISION,
        "models": {
            key: asdict(spec)
            for key, spec in sorted(COMMAND_MODEL_SUPPORT.items())
        },
    }
    encoded = json.dumps(
        canonical,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


MODEL_CATALOG_SHA256 = calculate_model_catalog_sha256()


def operand_shape(value: str) -> str:
    if not value:
        return "empty"
    if re.fullmatch(
        r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})",
        value,
    ):
        return "simple_shell_variable"
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        return "portable_ascii_literal"
    if value.startswith("-"):
        return "option_like"
    if any(char in value for char in "$*?[]`\\"):
        return "shell_or_pattern_syntax"
    if not value.isascii() or any(not char.isprintable() for char in value):
        return "non_ascii_or_control"
    return "other_ascii_literal"


def option_name_shape(value: str) -> str:
    if len(value) > 80:
        return "<long-option>"
    if re.fullmatch(r"--?[A-Za-z0-9][A-Za-z0-9_-]*", value):
        return value
    return "<nonstandard-option>"


def option_shapes(invocation: object) -> tuple[ParsedOptionShape, ...]:
    parsed: list[ParsedOptionShape] = []
    for option in invocation.flag_option_list:
        get_arg = getattr(option, "get_arg", None)
        argument = get_arg() if callable(get_arg) else None
        option_name = option.get_name()
        parsed.append(
            ParsedOptionShape(
                name=option_name_shape(option_name),
                has_argument=argument is not None,
                argument_shape=operand_shape(argument) if argument is not None else None,
            )
        )
    return tuple(parsed)


def match_invocation(
    model_key: str,
    options: tuple[ParsedOptionShape, ...],
    operands: tuple[str, ...],
) -> tuple[InvocationVariant | None, str]:
    spec = COMMAND_MODEL_SUPPORT.get(model_key)
    if spec is None:
        return None, "model_missing"
    if not spec.variants:
        return None, "no_verified_invocation"

    actual_options = tuple((option.name, option.has_argument) for option in options)
    candidates = [
        variant for variant in spec.variants if variant.options == actual_options
    ]
    if not candidates:
        return None, "unsupported_options"

    actual_operand_shapes = tuple(operand_shape(operand) for operand in operands)
    for variant in candidates:
        if variant.operand_shapes == actual_operand_shapes:
            return variant, "verified"
    return None, "unsupported_operand_shape"
