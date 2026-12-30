# RTCheck quality corpus C21 v1

This small, deterministic corpus contains original task scripts written for
RTCheck. It does not copy code from the paper, ShellCheck, or another project.
Every fixture is dedicated under CC0-1.0 and carries an SPDX identifier.

`manifest.json` records the fixture path, SHA-256, provenance, license,
ground-truth class, expected file state, expected diagnostics, and baseline
denominators. The integration test scans each fixture through the public CLI
and checks the recorded expectations. Updating a fixture requires updating its
hash, expected result, and the quality figures in the manifest and interface
documentation.

This is an initial contract corpus, not a statistically representative sample
of public shell repositories. Its project-owned fixtures isolate the supported
model boundary and one intentional assertion defect. It currently contains no
verified `RTC001` contract-defect example, so that live-corpus blocking rate is
reported with denominator zero. Policy-level verified-contract blocking is
covered separately by `tests/unit/test_policy.py`.

CC0-1.0: <https://creativecommons.org/publicdomain/zero/1.0/>
