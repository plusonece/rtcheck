# Runtime packaging baseline

The first runtime target is Linux x86-64 with Python 3.12 and Java 17. Until other Python versions pass the same clean-install and engine checks, package metadata limits the supported interpreter to Python 3.12. `uv.lock` is the dependency graph source of truth. It pins RT to the source archive for commit `76d4e58bf7ab1a5cafa1f30be1f41e6f73bad58d` and resolves RT's unpinned Shasta source to the recorded commit.

The embedded `runtime-manifest.json` records RT identity, the tested runtime, and the regular-type profile exposed by that RT revision. The profile describes its native byte range and line-feed behavior. It does not claim that every command, option, shell dialect, locale, or record format is supported.

Update the lockfile with the repository's Python 3.12 and the pinned uv version. Review every source revision and dependency change, rerun the clean-environment JVM smoke test, and update the runtime manifest and third-party notices when the packaged engine or resources change. The release bundle and wheelhouse generation are implemented and verified in C05.
