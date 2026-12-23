"""The Immich database image updates itself only behind its compatibility test.

Renovate must see every version involved, wait for the PR's checks before
merging, and the other images' publish workflow must leave this one alone: its
v0.15.x tags would hide the PostgreSQL version CloudNativePG reads from a tag.

Run: python3 -m unittest discover -s tests -p 'test_*.py'
"""

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = "Dockerfiles/cloudnative-vectorchord/Dockerfile"
TEST = "tests/immich_compat.py"
WORKFLOWS = ROOT / ".github" / "workflows"


class RenovateImmichDbGate(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((ROOT / "renovate.json").read_text())

    def test_updates_wait_for_the_checks(self):
        for path in (DOCKERFILE, TEST):
            with self.subTest(path=path):
                merged = {}
                for rule in self.config["packageRules"]:
                    if path in rule.get("matchFileNames", []):
                        merged.update(rule)
                self.assertIs(merged.get("automerge"), True)
                self.assertIs(merged.get("ignoreTests"), False, "updates must wait for the compatibility test")
                self.assertIs(merged.get("platformAutomerge"), False,
                              "GitHub's auto-merge waits only for required checks, not this image's")
                self.assertNotIn("enabled", merged, "would undo the preset's rule against PostgreSQL majors")

    def test_test_versions_are_tracked(self):
        manager = next(m for m in self.config["customManagers"]
                       if any(re.search(p.strip("/"), TEST) for p in m["managerFilePatterns"]))
        text = (ROOT / TEST).read_text()
        found = {m["depName"] for s in manager["matchStrings"]
                 for m in re.finditer(s.replace("(?<", "(?P<"), text)}
        self.assertEqual(found, {"ghcr.io/immich-app/immich-server", "valkey/valkey"})
        # The shared preset's config:recommended ignores **/tests/** unless
        # this repository sets its own ignorePaths.
        self.assertIn("ignorePaths", self.config)
        self.assertFalse([p for p in self.config["ignorePaths"] if "test" in p])

    def test_base_is_postgresql_16_on_bookworm(self):
        self.assertRegex((ROOT / DOCKERFILE).read_text(),
                         r"(?m)^FROM ghcr\.io/cloudnative-pg/postgresql:16\.\d+-standard-bookworm$")

    def test_only_its_own_workflow_publishes_it(self):
        others = (WORKFLOWS / "publish-runner-image.yml").read_text()
        self.assertIn("'!Dockerfiles/cloudnative-vectorchord/**'", others)
        self.assertIn("-not -path 'Dockerfiles/cloudnative-vectorchord/*'", others)
        own = (WORKFLOWS / "publish-cloudnative-vectorchord.yml").read_text()
        self.assertLess(own.index(TEST), own.index("docker push"), "test before pushing")


if __name__ == "__main__":
    unittest.main()
