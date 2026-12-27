# RTCheck

RTCheck is a planned static analyzer for data contracts across shell pipelines. It is being designed around the research prototype described in *RT: Regular Types for the Streaming Shell*.

The goal is to check whether commands connected by `|` exchange data in compatible formats, without running the script. When the analysis has enough evidence, RTCheck aims to report the source location, explain the mismatch, and provide a counterexample.

## Planned entry points

- **CLI** to check individual shell scripts, multiple files, or directories.

- **Pre-commit** to check staged shell scripts before a Git commit.

- **GitHub Actions** to run checks on pushes and pull requests.

The planned interfaces are:

```sh
rtcheck deploy.sh
rtcheck init --pre-commit
```

```yaml
- uses: plusonece/rtcheck@v1
```

## Project status

RTCheck is in the design and prototype-engineering stage. These commands and the GitHub Action are planned interfaces. An installable release is not available yet.
