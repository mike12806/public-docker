# Gitea's act_runner with the Alpine base packages kept current.
#
# Upstream last published gitea/act_runner:0.6.1 on 2026-04-30, so its Alpine
# packages are frozen at that build: brotli-libs 1.2.0-r0 carries
# CVE-2026-111497 (on CISA's KEV list), fixed in 1.2.1-r0. The publish workflow
# rebuilds this image weekly (and on any change here), so it picks up whatever
# Alpine has patched since the upstream build.
#
# Renovate bumps ACT_RUNNER_VERSION; the base image's entrypoint is inherited
# unchanged.

ARG ACT_RUNNER_VERSION=0.6.1
FROM gitea/act_runner:${ACT_RUNNER_VERSION}

RUN apk upgrade --no-cache
