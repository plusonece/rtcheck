# Third-party notices

## RT

RT is sourced from [atlas-brown/rt](https://github.com/atlas-brown/rt) at commit `76d4e58bf7ab1a5cafa1f30be1f41e6f73bad58d`, version `0.1.0`. The upstream repository declares the MIT License. Its license text is included in [`licenses/RT-MIT.txt`](licenses/RT-MIT.txt).

## dk.brics.automaton

The RT wheel contains `automaton.jar`, the `dk.brics.automaton` implementation, version `1.12-4`. The package is distributed under a BSD license. The license text and copyright notice are included in [`licenses/dk-brics-automaton-BSD.txt`](licenses/dk-brics-automaton-BSD.txt).

## Python dependencies

The runtime dependency versions and sources are locked in `uv.lock`.

| Package | Version | License and included notice |
| --- | --- | --- |
| JPype1 | 1.8.1 | Apache-2.0 in `licenses/JPype1-LICENSE.txt`; `licenses/JPype1-NOTICE.txt` |
| libdash | 0.5.3 | BSD terms and bundled-source notice in `licenses/libdash-COPYING.txt` |
| packaging | 26.4 | Dual-license statement and Apache-2.0 or BSD-2-Clause terms in the three `licenses/packaging-LICENSE*.txt` files |
| pash-annotations | 0.2.4 | Upstream wheel license in `licenses/pash-annotations-LICENSE.txt` |
| platformdirs | 4.16.0 | MIT in `licenses/platformdirs-MIT.txt` |
| pathspec | 1.1.1 | MPL-2.0 in `licenses/pathspec-MPL-2.0.txt` |
| PyYAML | 6.0.5 | MIT in `licenses/PyYAML-MIT.txt` |
| Shasta | 0.5 at `63fdd888b2bd69127d9762d87215ac1e9a8a4b53` | MIT in `licenses/Shasta-MIT.txt` |

When a runtime dependency changes, refresh this inventory from the resolved wheel metadata, compare the bundled license text with the upstream source, and run the license check before building a release archive.

## Container-only operating-system runtime

The OCI image adds Debian's `openjdk-17-jre-headless` package. Its Debian copyright and license files remain in `/usr/share/doc` in the image. This package is not added to the offline wheelhouse bundle; the image also includes the wheel and RT notices above.

The Linux bundle applies [`patches/rt-shasta-wheel-dependency.patch`](patches/rt-shasta-wheel-dependency.patch) to RT's packaging metadata. It changes the wheel dependency to the Shasta distribution version included in the bundle. The RT and Shasta source revisions remain recorded in the runtime manifest and wheelhouse manifest.
