# Runtime packaging baseline

The first runtime target is Linux x86-64 with Python 3.12 and Java 17. Until other Python versions pass the same clean-install and engine checks, package metadata limits the supported interpreter to Python 3.12. `uv.lock` is the dependency graph source of truth. It pins RT to the source archive for commit `76d4e58bf7ab1a5cafa1f30be1f41e6f73bad58d` and resolves RT's unpinned Shasta source to the recorded commit.

The embedded `runtime-manifest.json` records RT identity, the tested runtime, and the regular-type profile exposed by that RT revision. The profile describes its native byte range and line-feed behavior. It does not claim that every command, option, shell dialect, locale, or record format is supported.

Update the lockfile with the repository's Python 3.12 and the pinned uv version. Review every source revision and dependency change, rerun the clean-environment JVM smoke test, and update the runtime manifest and third-party notices when the packaged engine or resources change.

The Linux bundle build downloads the source archives for the recorded RT and Shasta commits and verifies their SHA-256 values before unpacking them. A small, versioned patch changes RT's Shasta dependency metadata to `shasta==0.5`. The bundled Shasta wheel is built from the commit in `uv.lock`, so installation resolves entirely from the included wheelhouse. The bundle records each wheel's filename, version, size, and SHA-256, then verifies every archive file before installation.

## C22 release candidate

The complete CLI candidate targets Linux x86-64, Python 3.12, and Java 17 or newer. Its archive contains this README, the RTCheck wheel, locked runtime wheelhouse, RT/JAR resources, runtime and wheelhouse manifests, the RT/Shasta packaging patch, third-party notices, license texts, and checksums. No macOS combination is declared until it passes the same clean-install and analysis checks.

`tests/integration/test_runtime_bundle.py` extracts the archive and installs it into a new virtual environment with package-index access disabled. It then runs the installed CLI from outside the source checkout, checks a data-contract diagnostic, and verifies the packaged JAR and wheel hashes. `tests/integration/test_rt_distribution.py` checks that a missing Java runtime produces a direct, actionable error. The CI workflow builds this candidate before running the full suite.

## C25 OCI container candidate

`packaging/Dockerfile` starts from the pinned Python 3.12 slim-bookworm image digest and installs the Debian OpenJDK 17 headless runtime. It installs the same offline bundle described above, runs as UID/GID 65532, and exposes `rtcheck` as its entrypoint. The action runtime mounts the source workspace read-only and keeps temporary files on a separate tmpfs.

Run the `Publish RTCheck container candidate` workflow manually to build, compare JSON reports and exit codes against the local CLI, and push a source-tagged candidate to `ghcr.io/plusonece/rtcheck`. The workflow prints the immutable image digest. The Action consumes that digest, not the mutable tag. GitHub Container Registry creates new packages as private; set the linked package to public before relying on anonymous pulls. After changing visibility, verify an unauthenticated pull by digest.

The container installs `openjdk-17-jre-headless` from the Python base's Debian package repositories. Debian package copyright and license texts remain under `/usr/share/doc` in the image; the runtime bundle's Python/RT notices remain under `/usr/share/doc/rtcheck`.

## Build the Linux candidate

Use Python 3.12, Java 17 or newer, uv 0.14.0, `curl`, `patch`, and `tar` on Linux x86-64.

```sh
packaging/build-linux-bundle.sh dist/rtcheck-linux-x86_64-py312.tar.gz
```

The build downloads the pinned sources and wheel dependencies. It writes a `.sha256` sidecar next to the archive.

## Install from the candidate

Verify the outer checksum, extract the archive, create and activate a Python 3.12 virtual environment, then run the included installer.

```sh
sha256sum -c rtcheck-linux-x86_64-py312.tar.gz.sha256
tar -xzf rtcheck-linux-x86_64-py312.tar.gz
python3.12 -m venv .venv
. .venv/bin/activate
./rtcheck-linux-x86_64-py312/install.sh
```

The installer checks Python, Java and the bundle's internal checksums. It installs only from the included wheelhouse and works without a package-index connection. The candidate is for Linux x86-64, Python 3.12, and Java 17 or newer.

The V1 worker reads at most 2 MiB of source per file, accepts JSON Lines messages up to 8 MiB, retains up to 64 KiB of stderr, and limits the JVM heap to 512 MiB. It exits on JVM out-of-memory errors so the parent can report a resource failure and recover the remaining batch.
