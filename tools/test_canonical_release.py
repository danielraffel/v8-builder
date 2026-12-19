#!/usr/bin/env python3
import base64
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import canonical_release as cr


def pins(milestone=161):
    return dict(
        milestone=milestone, source="chromium-stable-release-deps",
        skia_release_tag=f"chrome/m{milestone}", chrome_version=f"{milestone}.0.8219.1",
        v8="a" * 40, chromium_revision="b" * 40, chromium_deps_blob="c" * 40,
        built_skia="d" * 40, built_dawn="e" * 40, skia_lock_digest="sha256:" + "f" * 64,
    )


class CanonicalReleaseTests(unittest.TestCase):
    def test_concurrent_and_failed_attempts_require_no_new_build(self):
        target = "v8-m161"
        queued = dict(display_title=target, status="queued")
        failed = dict(display_title=target, status="completed", conclusion="failure")
        self.assertEqual(cr.dispatch_decision([], target), "dispatch")
        self.assertEqual(cr.dispatch_decision([queued], target, "fix"), "active")
        self.assertTrue(cr.dispatch_decision([failed], target).startswith("held"))
        self.assertEqual(cr.dispatch_decision([failed], target, "builder fix"), "dispatch")

    def test_no_write_dry_run_covers_frozen_draft_and_new_milestone(self):
        for frozen in (False, True):
            with self.subTest(frozen=frozen):
                lock = pins()
                skia = dict(tag_name="chrome/m161", draft=False, prerelease=False,
                            assets=[dict(name="skia-release-lock.json")])
                draft = dict(tag_name="v8-m161", draft=True, body=json.dumps({"pair": lock}))
                producer = lock | dict(schema=1, pair_policy="chrome-stable-v1",
                                       pair_release_tag="chrome/m161")
                with (patch.object(cr, "releases", side_effect=[[draft] if frozen else [], [skia]]),
                      patch.object(cr, "producer_lock", return_value=(producer, lock["skia_lock_digest"])),
                      patch.object(cr, "api", return_value=[{"workflow_runs": []}]) as api,
                      patch.object(cr, "milestone_lock", return_value=lock.copy()) as resolve,
                      patch.object(cr.subprocess, "run") as dispatch):
                    cr.coordinate("owner/v8", dry_run=True)
                dispatch.assert_not_called()
                self.assertEqual(resolve.call_count, 0 if frozen else 1)
                self.assertTrue(all(call.kwargs == {"paginate": True} for call in api.call_args_list))

    def test_existing_m160_and_m161_legacy_releases_do_not_enroll(self):
        for milestone in (160, 161):
            lock = pins(milestone)
            skia = dict(tag_name=f"chrome/m{milestone}", draft=False, prerelease=False,
                        assets=[dict(name="skia-release-lock.json")])
            with (patch.object(cr, "releases", side_effect=[[], [skia]]),
                  patch.object(cr, "producer_lock", return_value=(lock, lock["skia_lock_digest"])),
                  patch.object(cr, "milestone_lock") as resolve,
                  patch.object(cr, "api") as api):
                cr.coordinate("owner/v8")
            resolve.assert_not_called()
            api.assert_not_called()

    def test_refresh_requires_a_failed_draft(self):
        lock = pins()
        skia = dict(tag_name="chrome/m161", draft=False, prerelease=False,
                    assets=[dict(name="skia-release-lock.json")])
        producer = lock | dict(schema=1, pair_policy="chrome-stable-v1",
                               pair_release_tag="chrome/m161")
        with (patch.object(cr, "releases", side_effect=[[], [skia]]),
              patch.object(cr, "producer_lock", return_value=(producer, lock["skia_lock_digest"])),
              patch.object(cr, "milestone_lock") as resolve):
            with self.assertRaisesRegex(ValueError, "no failed draft"):
                cr.coordinate("owner/v8", "chrome/m161", retry_reason="Repair",
                              refresh_failed_pin=True)
        resolve.assert_not_called()

    def test_conflicting_tag_is_rejected_before_promotion(self):
        response = Mock(returncode=0, stdout=json.dumps({"object": {"sha": "b" * 40}}))
        with patch.object(cr.subprocess, "run", return_value=response):
            with self.assertRaisesRegex(ValueError, "different builder commit"):
                cr.verify_tag("owner/v8", "v8-m161", "a" * 40, allow_missing=True)

    def test_interrupted_draft_resumes_without_reupload_or_republish(self):
        lock = pins()
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "RELEASE_NOTES.md").write_text("Completed build\n")
            (directory / "release-metadata.json").write_text(json.dumps({"pair": lock}))
            archive = directory / "archive.zip"
            archive.write_bytes(b"archive bytes")

            def asset(path):
                return dict(name=path.name, digest="sha256:" + hashlib.sha256(path.read_bytes()).hexdigest())

            initial = dict(id=1, draft=True, tag_name="v8-m161", body=json.dumps({"pair": lock, "owner_run_id": 7, "builder_sha": "f" * 40}),
                           assets=[asset(archive)])
            full = dict(initial, assets=[asset(archive), asset(directory / "release-metadata.json")])
            public = dict(full, draft=False)
            gh = Mock()
            gh.asset_digest.return_value = initial["assets"][0]["digest"].split(":")[1]
            initial["assets"][0]["id"] = 2
            with (patch.object(cr, "reserved_release", side_effect=[initial, initial, full, public]),
                  patch.object(cr, "Gh", return_value=gh),
                  patch.object(cr, "api", return_value=public) as api,
                  patch.object(cr, "verify_tag") as verify_tag,
                  patch.dict(os.environ, GITHUB_RUN_ID="7", GITHUB_SHA="f" * 40)):
                cr.publish("owner/v8", "v8-m161", "M161", directory)
                cr.publish("owner/v8", "v8-m161", "M161", directory)
            gh.upload.assert_called_once_with("v8-m161", directory / "release-metadata.json")
            api.assert_called_once()
            self.assertEqual(verify_tag.call_count, 3)

    def test_duplicate_does_not_take_ownership_and_corrected_retry_can(self):
        lock = pins()
        draft = dict(id=10, tag_name="v8-m161", draft=True, assets=[],
                     body=json.dumps({"pair": lock, "owner_run_id": 7, "builder_sha": "a" * 40}))
        current = {"head_sha": "b" * 40}
        previous = dict(display_title="v8-m161", status="completed", conclusion="failure")
        encoded = base64.b64encode(json.dumps(lock).encode()).decode()
        args = ("owner/v8", "v8-m161", encoded, lock["v8"], lock["skia_release_tag"], "8")

        def gh_api(endpoint, method="GET", data=None):
            if method == "PATCH":
                return dict(draft, body=data["body"])
            return current if endpoint.endswith("/8") else previous

        with (patch.object(cr, "reserved_release", return_value=draft),
              patch.object(cr, "api", side_effect=gh_api) as api):
            self.assertFalse(cr.preflight(*args))
            self.assertEqual(api.call_count, 2)
            self.assertTrue(cr.preflight(*args, "Fix builder"))
            self.assertEqual(api.call_count, 5)
            self.assertEqual(json.loads(api.call_args.args[2]["body"])["owner_run_id"], 8)


if __name__ == "__main__":
    unittest.main()
