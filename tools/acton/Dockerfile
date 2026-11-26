# Acton (TON smart contract toolchain) in a container.
# Built from the official Linux x86_64 release with checksum verification.
FROM ubuntu:24.04

ARG ACTON_VERSION=1.2.1
ARG ACTON_ARCHIVE=acton-x86_64-unknown-linux-gnu.tar.gz

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /tmp/acton
RUN BASE="https://github.com/ton-blockchain/acton/releases/download/v${ACTON_VERSION}" \
 && curl -fsSL -o "${ACTON_ARCHIVE}" "${BASE}/${ACTON_ARCHIVE}" \
 && curl -fsSL -o "${ACTON_ARCHIVE}.sha256" "${BASE}/${ACTON_ARCHIVE}.sha256" \
 # The checksum file may contain "hash" or "hash  file_name" - take only the hash
 && echo "$(cut -d' ' -f1 "${ACTON_ARCHIVE}.sha256")  ${ACTON_ARCHIVE}" | sha256sum -c - \
 && tar -xzf "${ACTON_ARCHIVE}" \
 # The binary may be in a nested folder of the archive - find it
 && find . -type f -name acton -exec install -m 0755 {} /usr/local/bin/acton \; \
 && cd / && rm -rf /tmp/acton \
 && acton --version

WORKDIR /workspace
ENTRYPOINT ["acton"]