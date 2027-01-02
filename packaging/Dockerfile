# syntax=docker/dockerfile:1.7
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

ARG RTCHECK_SOURCE_REVISION=unknown

LABEL org.opencontainers.image.title="RTCheck" \
      org.opencontainers.image.description="Static data-contract checks across shell pipelines" \
      org.opencontainers.image.source="https://github.com/plusonece/rtcheck" \
      org.opencontainers.image.revision="${RTCHECK_SOURCE_REVISION}"

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates openjdk-17-jre-headless \
    && rm -rf /var/lib/apt/lists/*

ARG RTCHECK_BUNDLE=dist/rtcheck-linux-x86_64-py312.tar.gz
COPY ${RTCHECK_BUNDLE} /tmp/rtcheck-bundle.tar.gz

RUN set -eu; \
    mkdir -p /opt/rtcheck /tmp/rtcheck-bundle; \
    tar -xzf /tmp/rtcheck-bundle.tar.gz -C /tmp/rtcheck-bundle; \
    bundle="$(find /tmp/rtcheck-bundle -mindepth 1 -maxdepth 1 -type d -print -quit)"; \
    python3.12 -m venv /opt/rtcheck/venv; \
    PYTHON=/opt/rtcheck/venv/bin/python "$bundle/install.sh"; \
    mkdir -p /usr/share/doc/rtcheck; \
    cp "$bundle/README.md" /usr/share/doc/rtcheck/README.md; \
    cp "$bundle/THIRD_PARTY_NOTICES.md" /usr/share/doc/rtcheck/THIRD_PARTY_NOTICES.md; \
    cp -R "$bundle/licenses" /usr/share/doc/rtcheck/licenses; \
    rm -rf /tmp/rtcheck-bundle /tmp/rtcheck-bundle.tar.gz

ENV PATH="/opt/rtcheck/venv/bin:${PATH}" \
    JAVA_HOME="/usr/lib/jvm/java-17-openjdk-amd64" \
    LANG="C.UTF-8" \
    LC_ALL="C.UTF-8" \
    PYTHONDONTWRITEBYTECODE="1"

WORKDIR /workspace
USER 65532:65532
ENTRYPOINT ["rtcheck"]
CMD ["--help"]
