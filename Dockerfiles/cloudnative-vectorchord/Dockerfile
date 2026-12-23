# PostgreSQL 16 for CloudNativePG with VectorChord, for the Immich database.
#
# ghcr.io/tensorchord/cloudnative-vectorchord did this job until it stopped
# being updated: its last build is PostgreSQL 16.15, and 16.16 (2026-11-12)
# fixes a long list of CVEs. Same recipe here: CloudNativePG's own image, which
# already has pgvector, plus the VectorChord package. The base is "standard",
# not "system": the only difference is barman-cloud, which the cluster gets
# from CloudNativePG's Barman plugin instead.
#
# Stay on bookworm. trixie has another glibc and ICU, which can change sort
# order under existing indexes.
#
# Renovate updates the PostgreSQL minor and VectorChord, never the PostgreSQL
# major. tests/immich_compat.py upgrades a real Immich database to the new
# image before anything is merged or published.
FROM ghcr.io/cloudnative-pg/postgresql:16.16-standard-bookworm

# The upstream repository (formerly tensorchord/VectorChord) has had no release
# since this one. Immich's own images moved to the maintained fork, pgsty/vchord.
# renovate: datasource=github-releases depName=supervc-stack/VectorChord
ARG VCHORD_VERSION=1.1.1
ARG TARGETARCH

USER root
ADD https://github.com/supervc-stack/VectorChord/releases/download/${VCHORD_VERSION}/postgresql-16-vchord_${VCHORD_VERSION}-1_${TARGETARCH}.deb /tmp/vchord.deb
RUN apt-get install -y --no-install-recommends /tmp/vchord.deb \
    && rm -f /tmp/vchord.deb

# postgres, as in the base image. A number, so runAsNonRoot can check it.
USER 26
