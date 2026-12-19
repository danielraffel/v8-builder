#!/usr/bin/env python3
import base64
import io
import json
import unittest
from unittest.mock import patch

import milestone_pin as mp


class Response(io.BytesIO):
    pass


class MilestonePinTests(unittest.TestCase):
    def test_resolves_branch_head_and_exposes_dawn_mismatch(self):
        deps = """
          'skia_revision': '1111111111111111111111111111111111111111',
          'v8_revision': '2222222222222222222222222222222222222222',
          'dawn_revision': '3333333333333333333333333333333333333333',
        """

        def fake_open(url, timeout=30):
            if "chromiumdash" in url:
                return Response(json.dumps([{"milestone": 152, "chromium_branch": "7977"}]).encode())
            if "refs/branch-heads/7977?format=JSON" in url:
                return Response(b")]}'\n{\"commit\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}")
            if "DEPS?format=JSON" in url:
                return Response(b")]}'\n{\"id\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\"}")
            if "DEPS?format=TEXT" in url:
                return Response(base64.b64encode(deps.encode()))
            raise AssertionError(url)

        with patch.object(mp, "read_url", lambda url: fake_open(url).read()):
            lock = mp.milestone_lock(152, expected_skia="1" * 40, built_dawn="4" * 40)
        self.assertEqual(lock["v8"], "2" * 40)
        self.assertEqual(lock["dawn"], "3" * 40)
        self.assertEqual(lock["built_dawn"], "4" * 40)
        self.assertFalse(lock["dawn_matches_chromium"])

    def test_stable_resolves_chromium_by_exact_release_hash(self):
        row = {"platform": "Windows", "channel": "Stable", "milestone": 161,
               "version": "161.0.8219.1", "hashes": {"chromium": "a" * 40, "v8": "2" * 40}}
        deps = "\n".join(f"'{project}_revision': '{sha * 40}',"
                         for project, sha in (("skia", "1"), ("v8", "2"), ("dawn", "3")))

        def query(url):
            if "fetch_releases" in url:
                return [row]
            self.assertIn("/+/" + "a" * 40 + "/DEPS", url)
            return {"id": "b" * 40}

        with (patch.object(mp, "_milestone_info", return_value={"chromium_branch": "8219"}),
              patch.object(mp, "_json_url", side_effect=query),
              patch.object(mp, "read_url", return_value=base64.b64encode(deps.encode()))):
            lock = mp.milestone_lock(161, stable=True)
        self.assertEqual(lock["chrome_version"], row["version"])
        self.assertEqual(lock["chromium_revision"], "a" * 40)
        self.assertEqual(lock["chromium_deps_blob"], "b" * 40)
        self.assertEqual(lock["v8"], "2" * 40)

    def test_missing_stable_release_stays_pending(self):
        with (patch.object(mp, "_milestone_info", return_value={"chromium_branch": "8219"}),
              patch.object(mp, "_json_url", return_value=[])):
            self.assertIsNone(mp.milestone_lock(161, stable=True))

    def test_rejects_release_whose_skia_is_not_on_milestone_branch(self):
        deps = "\n".join(
            f"'{name}_revision': '{sha * 40}',"
            for name, sha in (("skia", "1"), ("v8", "2"), ("dawn", "3"))
        )
        fake_json = lambda url: {"commit": "a" * 40} if "branch-heads" in url else {"id": "b" * 40}
        with patch.object(mp, "_milestone_info", lambda milestone: {"chromium_branch": "7977"}), \
             patch.object(mp, "_json_url", fake_json), \
             patch.object(mp, "read_url", lambda *a, **k: base64.b64encode(deps.encode())):
            with self.assertRaisesRegex(SystemExit, "does not match published Skia"):
                mp.milestone_lock(152, expected_skia="9" * 40)

    def test_rejects_supplied_pins_that_disagree_with_skia_release(self):
        with patch.object(mp, "_skia_release_pins", return_value=("1" * 40, "4" * 40)):
            with self.assertRaisesRegex(SystemExit, "supplied Skia .* does not match"):
                mp.milestone_lock(152, expected_skia="9" * 40, skia_release_tag="chrome/m152")

    def test_records_built_skia_mismatch_without_overstating_tuple(self):
        with patch.object(mp, "_milestone_info", lambda milestone: {"chromium_branch": "7977"}), \
             patch.object(mp, "_json_url", lambda url: {"commit": "a" * 40} if "branch-heads" in url else {"id": "b" * 40}), \
             patch.object(mp, "read_url", lambda url: base64.b64encode((
                 "'skia_revision': '1111111111111111111111111111111111111111',\n"
                 "'v8_revision': '2222222222222222222222222222222222222222',\n"
                 "'dawn_revision': '3333333333333333333333333333333333333333',\n"
             ).encode())):
            lock = mp.milestone_lock(
                152, built_skia="9" * 40, built_dawn="4" * 40,
                skia_release_tag="chrome/m152")
        self.assertEqual(lock["built_skia"], "9" * 40)
        self.assertFalse(lock["skia_matches_chromium"])
        self.assertFalse(lock["dawn_matches_chromium"])


if __name__ == "__main__":
    unittest.main()
