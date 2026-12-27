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
```

## Planned integrations

- **Pre-commit** to check staged shell scripts before a Git commit.
- **GitHub Actions** to run checks on pushes and pull requests.

Their planned interfaces are:

```sh
rtcheck init --pre-commit
```

```yaml
- uses: plusonece/rtcheck@v1
```

## Project status

The CLI and a Linux offline installation candidate are under development. Pre-commit and GitHub Actions are not implemented yet. Mismatch diagnostics currently use warning severity while evidence-based default blocking is being built. No public release or project license has been published yet.
