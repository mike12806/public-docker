#!/usr/bin/env python3
"""Immich keeps working when its database moves to a new cloudnative-vectorchord image.

Does what the real upgrade does, on a throwaway database:

1. Start the baseline image (the newest published one) with Immich, upload
   photos through Immich's API and give them search and face vectors.
2. Stop both, start the image under test on the same data directory, and start
   Immich again. Immich checks the PostgreSQL and extension versions, updates
   VectorChord and rebuilds its indexes itself at startup.
3. Check that Immich is healthy with no schema drift, that nothing was lost,
   that vector search still finds the right photos (through the index and
   through Immich's API), and that a new photo can be added.

Not covered: machine learning. The vectors are made up, so no model runs.

Usage: tests/immich_compat.py <image>
Needs docker and Python 3, nothing else.
"""

import json
import math
import random
import re
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = ROOT / "Dockerfiles" / "cloudnative-vectorchord" / "Dockerfile"

# renovate: datasource=docker depName=ghcr.io/immich-app/immich-server
IMMICH_VERSION = "v4.0.1"
# renovate: datasource=docker depName=valkey/valkey
VALKEY_VERSION = "9"
IMMICH_IMAGE = f"ghcr.io/immich-app/immich-server:{IMMICH_VERSION}"
VALKEY_IMAGE = f"docker.io/valkey/valkey:{VALKEY_VERSION}"

OUR_REPO = "mike12806/public-docker/cloudnative-vectorchord"
# Only used until our own image has been published once.
FIRST_BASELINE = "ghcr.io/tensorchord/cloudnative-vectorchord:16.15-1.1.1"

PHOTOS = 24
# The live server's search model. Immich empties smart_search and resizes its
# vectors at startup when they don't fit the model, and its default is another.
DIMENSIONS = 512
IMMICH_CONFIG = {"machineLearning": {"clip": {"modelName": "ViT-B-32__openai"}}}
TOP = 5

RUN = f"immich-compat-{uuid.uuid4().hex[:8]}"
DB, IMMICH, REDIS = f"{RUN}-db", f"{RUN}-immich", f"{RUN}-redis"
DB_VOLUME, PHOTO_VOLUME = f"{RUN}-db", f"{RUN}-photos"

# CloudNativePG images have no entrypoint of their own (the operator runs
# them), so do what it does: initdb once, then postgres. Locale, extensions
# and settings follow gh_hdc kubernetes/cloudnative-pg/databases/immich-postgres.yaml.
START_POSTGRES = """
if [ ! -s /pgdata/data/PG_VERSION ]; then
  initdb -D /pgdata/data -U postgres -A trust -E UTF8 --locale=C
  echo "host all all all trust" >> /pgdata/data/pg_hba.conf
fi
exec postgres -D /pgdata/data -c listen_addresses='*' -c unix_socket_directories=/tmp \
  -c shared_preload_libraries=vchord -c wal_level=logical -c max_worker_processes=32
"""
EXTENSIONS = ["vchord", "cube", "earthdistance", "pg_trgm", "unaccent", '"uuid-ossp"']


class Failure(Exception):
    pass


def check(condition, message):
    if not condition:
        raise Failure(message)
    print(f"  ok: {message}")


def step(message):
    print(f"\n== {message}", flush=True)


def docker(*args, input=None, quiet=False):
    result = subprocess.run(["docker", *args], input=input, capture_output=True, text=True)
    if result.returncode and not quiet:
        raise Failure(f"docker {' '.join(args[:3])} failed: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def logs(container):
    result = subprocess.run(["docker", "logs", container], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)


def running(container):
    return docker("inspect", "-f", "{{.State.Running}}", container, quiet=True) == "true"


def wait_for(what, container, ready, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not running(container):
            raise Failure(f"{what} stopped while starting")
        if ready():
            return
        time.sleep(1)
    raise Failure(f"{what} was not ready after {seconds}s")


# --- PostgreSQL ---------------------------------------------------------------

def psql(sql, database="immich"):
    return docker("exec", "-i", DB, "psql", "-h", "/tmp", "-U", "postgres", "-d", database,
                  "-qAt", "-v", "ON_ERROR_STOP=1", input=sql)


def start_postgres(image):
    docker("run", "--rm", "--user", "0", "-v", f"{DB_VOLUME}:/pgdata", image, "chown", "26:26", "/pgdata")
    # SIGINT is PostgreSQL's fast shutdown: clean, without waiting for clients.
    docker("run", "-d", "--name", DB, "--network", RUN, "--network-alias", "database", "--shm-size", "256m",
           "--stop-signal", "SIGINT", "-v", f"{DB_VOLUME}:/pgdata", image, "bash", "-ec", START_POSTGRES)
    # Over TCP: initdb's own temporary server only listens on a socket.
    wait_for("PostgreSQL", DB, lambda: "accepting" in docker("exec", DB, "pg_isready", "-h", "127.0.0.1", quiet=True), 90)


def stop(container):
    docker("stop", "-t", "60", container)
    code = docker("inspect", "-f", "{{.State.ExitCode}}", container)
    docker("rm", container)
    return code


# --- Immich -------------------------------------------------------------------

class Immich:
    def __init__(self, config):
        docker("run", "-d", "--name", IMMICH, "--network", RUN, "-p", "127.0.0.1::2283",
               "-v", f"{PHOTO_VOLUME}:/data", "-v", f"{config}:/immich.json:ro",
               "-e", "IMMICH_CONFIG_FILE=/immich.json",
               "-e", "DB_URL=postgres://postgres:unused@database:5432/immich",
               "-e", "REDIS_HOSTNAME=redis",
               IMMICH_IMAGE)
        self.url = "http://" + docker("port", IMMICH, "2283/tcp").splitlines()[0] + "/api"
        self.token = None
        wait_for("Immich", IMMICH, self.up, 240)
        output = logs(IMMICH)
        if "No schema drift detected" not in output:
            lines = output.splitlines()
            print("\n".join(line for i, line in enumerate(lines)
                            if any(re.search("drift|WARN|ERROR", near) for near in lines[max(0, i - 3):i + 1])))
        check("No schema drift detected" in output, "Immich started and found no schema drift")

    def up(self):
        try:
            return self.call("GET", "/server/ping").get("res") == "pong"
        except (OSError, Failure):
            return False

    def call(self, method, path, body=None, headers=None):
        headers = dict(headers or {})
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(self.url + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            raise Failure(f"{method} {path} returned {error.code}: {error.read().decode()[:500]}") from error

    def login(self, sign_up=False):
        account = {"email": "test@example.com", "password": "immich-compat"}
        if sign_up:
            self.call("POST", "/auth/admin-sign-up", {**account, "name": "Test"})
        self.token = self.call("POST", "/auth/login", account)["accessToken"]

    def upload(self, number):
        boundary = uuid.uuid4().hex
        taken = f"2026-01-{number % 28 + 1:02d}T12:00:00.000Z"
        parts = b"".join(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{taken}\r\n'.encode()
            for name in ("fileCreatedAt", "fileModifiedAt"))
        body = (parts + f'--{boundary}\r\nContent-Disposition: form-data; name="assetData"; '
                f'filename="photo-{number}.png"\r\nContent-Type: image/png\r\n\r\n'.encode()
                + png(number) + f"\r\n--{boundary}--\r\n".encode())
        result = self.call("POST", "/assets", body, {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        if result["status"] != "created":
            raise Failure(f"upload of photo {number}: {result}")
        return result["id"]

    def idle(self):
        return not any(queue["statistics"][state] for queue in self.call("GET", "/queues")
                       for state in ("active", "waiting", "delayed"))

    def similar(self, asset):
        found = self.call("POST", "/search/smart", {"queryAssetId": asset, "size": TOP})
        return [item["id"] for item in found["assets"]["items"]]


def png(number):
    """A 32x32 single-colour PNG, a different colour for each number."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    row = b"\0" + bytes([number * 9 % 256, number * 5 % 256, 128]) * 32
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 32, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * 32)) + chunk(b"IEND", b""))


# --- Vectors ------------------------------------------------------------------

def vectors():
    """Vectors along an arc with uneven gaps, so every photo has clear nearest neighbours."""
    rng = random.Random(16)
    a = [rng.gauss(0, 1) for _ in range(DIMENSIONS)]
    b = [rng.gauss(0, 1) for _ in range(DIMENSIONS)]
    for i in range(PHOTOS):
        angle = 2.8 * (i + i * i / (2 * PHOTOS)) / (1.5 * PHOTOS)
        yield [math.cos(angle) * x + math.sin(angle) * y for x, y in zip(a, b)]


def add_vectors(assets):
    rows = ",\n".join(f"('{asset}', '[{','.join(f'{x:.5f}' for x in vector)}]')"
                      for asset, vector in zip(assets, vectors()))
    psql(f"""
      CREATE TEMP TABLE v (id uuid, embedding halfvec({DIMENSIONS}));
      INSERT INTO v VALUES {rows};
      INSERT INTO smart_search ("assetId", embedding) SELECT id, l2_normalize(embedding) FROM v
        ON CONFLICT ("assetId") DO UPDATE SET embedding = excluded.embedding;
      INSERT INTO asset_face ("assetId", "ownerId", "assetVisibility")
        SELECT asset.id, "ownerId", visibility FROM asset JOIN v USING (id);
      INSERT INTO face_search ("faceId", embedding)
        SELECT f.id, l2_normalize(v.embedding) FROM asset_face f JOIN v ON v.id = f."assetId";
    """)


def nearest(table, key, index):
    """{row: its nearest rows, itself first}, through the vector index or by comparing every row."""
    # Immich sets probes on its own connections. 1 goes with the single list
    # it gives an index over this few rows.
    settings = f"SET {'enable_seqscan' if index else 'enable_indexscan'} = off; SET vchordrq.probes = 1;"
    # One query per vector, as Immich does.
    queries = []
    for line in psql(f'SELECT "{key}", embedding FROM {table};').splitlines():
        row, vector = line.split("|")
        distance = f"embedding <=> '{vector}'::halfvec({DIMENSIONS})"
        queries.append(f"""SELECT '{row} ' || string_agg(id::text, ',' ORDER BY d) FROM
          (SELECT "{key}" AS id, {distance} AS d FROM {table} ORDER BY {distance} LIMIT {TOP}) n;""")
    if index:
        name = {"smart_search": "clip_index", "face_search": "face_index"}[table]
        check(f"using {name}" in psql(f"{settings} EXPLAIN {queries[0]}"), f"{table} queries use {name}")
    return {line.split()[0]: line.split()[1].split(",") for line in psql(settings + "".join(queries)).splitlines()}


def check_search(immich, assets):
    # VectorChord's scan is approximate by design: allow a rare miss further
    # down the list, never for the photo itself.
    for table, key in (("smart_search", "assetId"), ("face_search", "faceId")):
        exact, found = nearest(table, key, index=False), nearest(table, key, index=True)
        wrong = [row for row in exact if found.get(row, [None])[0] != row]
        for row in wrong[:3]:
            print(f"  {table} {row}\n    exact: {exact[row]}\n    index: {found.get(row)}")
        check(len(exact) == PHOTOS and not wrong,
              f"{table}: vectors that find themselves first: {len(exact) - len(wrong)} of {PHOTOS}")
        hits = sum(len(set(found[row]) & set(exact[row])) for row in exact) / (PHOTOS * TOP)
        check(hits >= 0.95, f"{table}: the index finds {hits:.0%} of the true nearest neighbours")
        if table == "smart_search":
            truth = exact
    hits = sum(len(set(immich.similar(a)) & set(truth[a])) for a in assets) / (PHOTOS * TOP)
    check(hits >= 0.95, f"Immich's similar-photo search returns {hits:.0%} of the true nearest photos")


def contents():
    """Every photo and vector, as {row: value}."""
    return dict(line.split("|", 1) for line in psql("""
      SELECT 'photo ' || id, encode(checksum, 'hex') FROM asset
      UNION ALL SELECT 'search vector ' || "assetId", embedding::text FROM smart_search
      UNION ALL SELECT 'face vector ' || "faceId", embedding::text FROM face_search;""").splitlines())


def check_contents(before):
    after = contents()
    changed = [row for row in sorted(before.keys() | after.keys()) if before.get(row) != after.get(row)]
    for row in changed[:3]:
        print(f"  {row}\n    before: {str(before.get(row))[:150]}\n    after:  {str(after.get(row))[:150]}")
    check(not changed, f"of {len(before)} photos and vectors, {len(changed)} changed")


# --- Images -------------------------------------------------------------------

def baseline():
    """The newest image published from this repository: what the live database runs, or is about to."""
    try:
        with urllib.request.urlopen(f"https://ghcr.io/token?scope=repository:{OUR_REPO}:pull", timeout=30) as r:
            token = json.load(r)["token"]
        request = urllib.request.Request(f"https://ghcr.io/v2/{OUR_REPO}/tags/list?n=1000",
                                         headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=30) as r:
            tags = json.load(r)["tags"] or []
    except urllib.error.HTTPError as error:
        # GHCR's answers for a package that doesn't exist yet.
        if error.code not in (401, 403, 404):
            raise
        tags = []
    if not tags:  # Also what a first push that failed halfway leaves behind.
        print(f"Nothing published yet, starting from {FIRST_BASELINE}")
        return FIRST_BASELINE
    stamped = [t for t in tags if re.fullmatch(r"\d+\.\d+-\d+\.\d+\.\d+-\d{12}", t)]
    if not stamped:
        raise Failure(f"no usable tag among {tags}")
    return f"ghcr.io/{OUR_REPO}:{max(stamped, key=lambda t: t.rsplit('-', 1)[1])}"


def pinned_versions():
    text = DOCKERFILE.read_text()
    postgres = re.search(r"^FROM ghcr\.io/cloudnative-pg/postgresql:(\d+\.\d+)-", text, re.M).group(1)
    return postgres, re.search(r"^ARG VCHORD_VERSION=(\S+)$", text, re.M).group(1)


def versions():
    postgres = psql("SHOW server_version;").split()[0]
    rows = psql("SELECT name, default_version, installed_version FROM pg_available_extensions "
                "WHERE name IN ('vchord', 'vector') ORDER BY name DESC;")
    print(f"  PostgreSQL {postgres}; extensions (name|in the image|in the database): {' '.join(rows.split())}")
    return postgres, dict((r.split("|")[0], r.split("|")[1:]) for r in rows.splitlines())


def main(image, config):
    postgres, vchord = pinned_versions()
    old = baseline()
    with ThreadPoolExecutor() as pool:
        list(pool.map(lambda name: docker("pull", "-q", name), (old, IMMICH_IMAGE, VALKEY_IMAGE)))
    docker("network", "create", RUN)
    docker("run", "-d", "--name", REDIS, "--network", RUN, "--network-alias", "redis", VALKEY_IMAGE)

    step(f"Immich {IMMICH_VERSION} on the baseline, {old}")
    start_postgres(old)
    psql("CREATE DATABASE immich;", database="postgres")
    psql("".join(f"CREATE EXTENSION IF NOT EXISTS {name} CASCADE;" for name in EXTENSIONS))
    immich = Immich(config)
    versions()
    immich.login(sign_up=True)
    assets = [immich.upload(i) for i in range(PHOTOS)]
    # So that nothing changes the rows while they are being compared.
    wait_for("Immich's job queue", IMMICH, immich.idle, 120)
    add_vectors(assets)
    # Immich built the indexes on empty tables, and VectorChord ranks rows added
    # to such a clip_index badly until it is rebuilt. A database in use has one
    # built from its data.
    psql("REINDEX INDEX clip_index; REINDEX INDEX face_index;")
    check_search(immich, assets)
    # Immich's first start imports its place names in the background, and only
    # adds that table's indexes at the end. Stopped halfway, the next start
    # rightly reports them missing.
    wait_for("Immich's place name import", IMMICH, lambda: psql(
        "SELECT 1 FROM system_metadata WHERE key = 'reverse-geocoding-state';") == "1", 180)
    stop(IMMICH)
    before = contents()
    counts = {kind: sum(row.startswith(kind) for row in before) for kind in ("photo", "search vector", "face vector")}
    check(set(counts.values()) == {PHOTOS}, f"rows to carry over: {counts}")
    check(stop(DB) == "0", "PostgreSQL shut down cleanly")

    step(f"The same data on {image}")
    start_postgres(image)
    running_version, extensions = versions()
    check(running_version == postgres, f"PostgreSQL is {postgres}, as in the Dockerfile")
    check(extensions["vchord"][0] == vchord, f"the image has VectorChord {vchord}, as in the Dockerfile")
    immich = Immich(config)
    check(versions()[1]["vchord"][1] == vchord, f"the database uses VectorChord {vchord}")
    immich.login()
    check_contents(before)
    check_search(immich, assets)
    immich.upload(PHOTOS)
    count = immich.call("GET", "/assets/statistics")["total"]
    check(count == PHOTOS + 1, f"a new photo can be added ({count} in total)")
    stop(IMMICH)
    crashes = [line for line in logs(DB).splitlines() if re.search(r"PANIC|terminated by signal", line)]
    check(not crashes, "PostgreSQL logged no crash")
    check(stop(DB) == "0", "PostgreSQL shut down cleanly")
    print("\nImmich compatibility test passed.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    workdir = tempfile.TemporaryDirectory()
    config_file = Path(workdir.name) / "immich.json"
    config_file.write_text(json.dumps(IMMICH_CONFIG))
    Path(workdir.name).chmod(0o755)
    try:
        main(sys.argv[1], config_file)
    except Failure as failure:
        for container in (DB, IMMICH):
            print(f"\n--- last log lines of {container}\n" + "\n".join(logs(container).splitlines()[-60:]))
        sys.exit(f"\n::error::Immich compatibility test: {failure}")
    finally:
        docker("rm", "-f", IMMICH, DB, REDIS, quiet=True)
        docker("volume", "rm", "-f", DB_VOLUME, PHOTO_VOLUME, quiet=True)
        docker("network", "rm", RUN, quiet=True)
