# RTCheck

RTCheck is a static analyzer for data contracts across shell pipelines, based on the research prototype described in *RT: Regular Types for the Streaming Shell*.

It checks whether commands connected by `|` exchange data in compatible formats, without running the script. Diagnostics include source locations and counterexamples when RT can provide them.

## Run from source

The development CLI scans one or more shell scripts and directories. Set up Python 3.12, Java 17 or newer, and uv 0.14.0, then run:

```sh
uv sync --locked --extra dev
uv run rtcheck --help
uv run rtcheck deploy.sh
uv run rtcheck --format json ./scripts
uv run rtcheck --format github ./scripts
```

## Integrations

- **Pre-commit**: initialize the local hook with `rtcheck init --pre-commit`.
- **GitHub Actions**: run the pinned RTCheck container against the checked-out workspace.

The Action is available from this repository. Use a reviewed immutable commit reference:

```sh
rtcheck init --pre-commit
```

```yaml
- uses: plusonece/rtcheck@4e0d33bd89cd8be1995babba709fa377f7cb4e2e
  with:
    paths: |
      deploy.sh
      scripts/
    fail-on: error
```

## Project status

The command-line interface supports text, JSON V1, and GitHub workflow annotation output. Verified contract violations block by default; potential conflicts and heuristic hints are warnings. The Linux x86-64, Python 3.12, Java 17+ offline installation candidate passes a clean-environment install and CLI scan; no archive has been publicly released. Pre-commit initialization, staged-snapshot handling, file selection, and batching have end-to-end validation. The composite GitHub Action uses a public, digest-pinned container and exposes a machine-readable report path. No project license has been published yet.

The initial [quality corpus and its denominators](tests/corpus/README.md) use original CC0 fixtures and state the limits of the current command-model coverage.
