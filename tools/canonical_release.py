#!/usr/bin/env python3
"""Reserve and dispatch one V8 build per enrolled Skia milestone."""

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from release_asset_guard import Gh, existing_assets, plan, sha256_file, REFUSE, UPLOAD

from milestone_pin import milestone_lock

SKIA_REPO = "danielraffel/skia-builder"
SHA = re.compile(r"[a-f0-9]{40}")
RETRYABLE = {"failure", "cancelled", "timed_out"}
SKIA_TAG = re.compile(r"chrome/m([0-9]+)(?:-attested\.([1-9][0-9]*))?")


def canonical_tag(skia_tag):
    milestone, successor = SKIA_TAG.fullmatch(skia_tag).groups()
    return f"v8-m{milestone}" + (f"-r{successor}" if successor else "")


def api(endpoint, method="GET", data=None, paginate=False):
    args = ["gh", "api", "--method", method]
    if paginate:
        args += ["--paginate", "--slurp"]
    args.append(endpoint)
    if data is not None:
        args += ["--input", "-"]
    result = subprocess.run(
        args, input=None if data is None else json.dumps(data), text=True,
        stdout=subprocess.PIPE, check=True)
    return json.loads(result.stdout)


def releases(repo):
    return [row for page in api(f"repos/{repo}/releases?per_page=100", paginate=True)
            for row in page]


def producer_lock(repo, release):
    asset, = (a for a in release["assets"] if a["name"] == "skia-release-lock.json")
    raw = subprocess.check_output([
        "gh", "api", "-H", "Accept: application/octet-stream",
        f"repos/{repo}/releases/assets/{asset['id']}"])
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    if asset.get("digest") != digest:
        raise ValueError("Skia release lock digest mismatch")
    return json.loads(raw), digest


def binding(lock, tag, digest):
    milestone = int(SKIA_TAG.fullmatch(tag)[1])
    if (lock.get("schema") != 1 or lock.get("milestone") != milestone
            or lock.get("skia_release_tag") != f"chrome/m{milestone}"
            or lock.get("pair_release_tag") != tag
            or not all(SHA.fullmatch(lock.get(key, "")) for key in ("built_skia", "built_dawn"))):
        raise ValueError(f"Invalid producer lock for {tag}")
    return {key: lock[key] for key in ("milestone", "built_skia", "built_dawn")} | {
        "skia_release_tag": tag, "skia_lock_digest": digest}


def draft_lock(draft, expected):
    lock = json.loads(draft["body"])["pair"]
    if (lock.get("source") != "chromium-stable-release-deps"
            or any(lock.get(key) != value for key, value in expected.items())
            or not all(SHA.fullmatch(lock.get(key, ""))
                       for key in ("v8", "chromium_revision", "chromium_deps_blob"))):
        raise ValueError(f"{draft['tag_name']} has a different or invalid frozen build")
    return lock


def dispatch_decision(runs, target, retry_reason=""):
    matches = [r for r in runs if r["display_title"] == target]
    if not matches:
        return "dispatch"
    if any(r["status"] != "completed" for r in matches):
        return "active"
    if retry_reason.strip() and all(r.get("conclusion") in RETRYABLE for r in matches):
        return "dispatch"
    return "held (rerun failed jobs on the existing run)"


def coordinate(repo, requested=None, dry_run=False, retry_reason="", refresh_failed_pin=False):
    if retry_reason.strip() and not requested:
        raise ValueError("A replacement run must explicitly name one Skia release")
    if refresh_failed_pin and not retry_reason.strip():
        raise ValueError("Replacing a failed pin requires a retry reason")
    known = releases(repo)
    targets = []
    for release in releases(SKIA_REPO):
        tag = release["tag_name"]
        if (release["draft"] or release["prerelease"]
                or not SKIA_TAG.fullmatch(tag)
                or (requested and requested != tag)
                or not any(a["name"] == "skia-release-lock.json" for a in release["assets"])):
            continue
        canonical = canonical_tag(tag)
        if any(r["tag_name"] == canonical and not r["draft"] for r in known):
            print(f"{canonical}: already published")
            continue
        lock, digest = producer_lock(SKIA_REPO, release)
        if lock.get("pair_policy") != "chrome-stable-v1":
            continue
        expected = binding(lock, tag, digest)
        if SKIA_TAG.fullmatch(tag)[2]:
            reason = lock.get("release_reason", "")
            if not reason.strip():
                raise ValueError(f"{tag} is missing a successor reason")
            expected["release_reason"] = reason
        candidates = [r for r in known if r["tag_name"] == canonical]
        if len(candidates) > 1:
            raise ValueError(f"Multiple releases reserve {canonical}")
        saved = candidates[0] if candidates else None
        if saved and not saved["draft"]:
            print(f"{canonical}: already published")
            continue
        if refresh_failed_pin and saved is None:
            raise ValueError(f"{canonical} has no failed draft to refresh")
        reservation = json.loads(saved["body"]) if saved else {}
        owner = reservation.get("owner_run_id")
        if saved:
            pair = draft_lock(saved, expected)
            if refresh_failed_pin:
                if not owner or saved["assets"]:
                    raise ValueError("Only a previously attempted draft with no uploaded assets can be repinned")
                prior = api(f"repos/{repo}/actions/runs/{owner}")
                if prior["display_title"] != canonical or prior["conclusion"] not in RETRYABLE:
                    raise ValueError(f"{canonical} has no failed attempt eligible for repinning")
        if not saved or refresh_failed_pin:
            stable = milestone_lock(expected["milestone"], built_skia=expected["built_skia"],
                                    built_dawn=expected["built_dawn"], skia_release_tag=lock["skia_release_tag"],
                                    stable=True)
            if not stable:
                print(f"{canonical}: waiting for Chrome Stable")
                continue
            stable.update(expected)
            if refresh_failed_pin:
                if stable["v8"] == pair["v8"]:
                    raise ValueError("Chrome Stable still resolves to the already-frozen V8 revision")
                reservation.setdefault("superseded_pins", []).append({
                    "pair": pair, "run_id": owner, "reason": retry_reason})
            reservation["pair"] = pair = stable
            if not dry_run:
                if saved:
                    current = reserved_release(repo, canonical)
                    prior = api(f"repos/{repo}/actions/runs/{owner}")
                    if (not current["draft"] or current["id"] != saved["id"]
                            or current["body"] != saved["body"] or current["assets"]
                            or prior["display_title"] != canonical or prior["conclusion"] not in RETRYABLE):
                        raise ValueError("The previous reservation changed while resolving Stable")
                    updated = api(f"repos/{repo}/releases/{saved['id']}", "PATCH", {
                        "body": json.dumps(reservation, sort_keys=True)})
                    if not updated["draft"] or json.loads(updated["body"]) != reservation:
                        raise ValueError("Could not verify the replacement pin on the same draft")
                else:
                    api(f"repos/{repo}/releases", "POST", {
                        "tag_name": canonical, "target_commitish": os.environ["GITHUB_SHA"],
                        "draft": True, "name": canonical, "body": json.dumps(reservation, sort_keys=True)})
        targets.append((canonical, pair, owner))
    if not targets:
        return

    endpoint = f"repos/{repo}/actions/workflows/build-v8.yml"
    runs = [run for page in api(f"{endpoint}/runs?branch=main&per_page=100", paginate=True)
            for run in page["workflow_runs"]]
    for canonical, pair, owner in targets:
        if owner is not None:
            owned_run = api(f"repos/{repo}/actions/runs/{owner}")
            decision = dispatch_decision([owned_run], canonical, retry_reason)
        else:
            decision = dispatch_decision(runs, canonical, retry_reason)
        print(f"{canonical}: {decision} at V8 {pair['v8']}")
        if decision == "dispatch" and not dry_run:
            subprocess.run([
                "gh", "workflow", "run", "build-v8.yml", "--repo", repo, "--ref", "main",
                "-f", "platforms=all", "-f", f"release_target_id={canonical}",
                "-f", f"v8_revision={pair['v8']}",
                "-f", "lkgr_lock_b64=" + base64.b64encode(json.dumps(pair).encode()).decode(),
                "-f", f"skia_release_tag={pair['skia_release_tag']}",
                "-f", "skip_release=false", "-f", "force_github_runners=true",
                "-f", f"release_reason={retry_reason}",
            ], check=True)


def reserved_release(repo, tag):
    matches = [r for r in releases(repo) if r["tag_name"] == tag]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one reservation for {tag}")
    return matches[0]


def preflight(repo, tag, encoded, revision, skia_tag, run_id, retry_reason=""):
    reservation = reserved_release(repo, tag)
    if not reservation["draft"]:
        return False
    lock = json.loads(base64.b64decode(encoded, validate=True))
    draft = json.loads(reservation["body"])
    if (draft["pair"] != lock or revision != lock["v8"] or skia_tag != lock["skia_release_tag"]
            or tag != canonical_tag(skia_tag)):
        raise ValueError("Build inputs do not match the reserved Chrome Stable pin")
    run_id = int(run_id)
    current = api(f"repos/{repo}/actions/runs/{run_id}")
    owner = draft.get("owner_run_id")
    if owner and owner != run_id:
        previous = api(f"repos/{repo}/actions/runs/{owner}")
        if previous["display_title"] != tag or dispatch_decision([previous], tag, retry_reason) != "dispatch":
            return False
        if reservation["assets"]:
            raise ValueError("Draft uploads already started; rerun the original publication job")
    if owner == run_id:
        if draft.get("builder_sha") != current["head_sha"]:
            raise ValueError("Owned draft builder SHA changed")
        return True
    draft.update(owner_run_id=run_id, builder_sha=current["head_sha"])
    if retry_reason.strip():
        draft["retry_reason"] = retry_reason
    result = api(f"repos/{repo}/releases/{reservation['id']}", "PATCH", {
        "body": json.dumps(draft, sort_keys=True), "target_commitish": current["head_sha"]})
    if result["id"] != reservation["id"] or not result["draft"] or json.loads(result["body"]) != draft:
        raise ValueError("Could not claim the draft reservation")
    return True


def verify_tag(repo, tag, builder_sha, allow_missing=False):
    result = subprocess.run(["gh", "api", f"repos/{repo}/git/ref/tags/{tag}"],
                            capture_output=True, text=True)
    if result.returncode:
        if allow_missing and "HTTP 404" in result.stderr:
            return
        result.check_returncode()
    if json.loads(result.stdout)["object"]["sha"] != builder_sha:
        raise ValueError(f"{tag} points to a different builder commit")


def publish(repo, tag, title, directory):
    reservation = reserved_release(repo, tag)
    metadata = json.loads((directory / "release-metadata.json").read_text())
    builder_sha = os.environ["GITHUB_SHA"]
    if not reservation["draft"]:
        local = {p.name: "sha256:" + sha256_file(p)
                 for p in [*directory.glob("*.zip"), *directory.glob("*.json")]}
        if {a["name"]: a.get("digest") for a in reservation["assets"]} != local:
            raise ValueError("Published canonical assets differ from this run")
        verify_tag(repo, tag, builder_sha)
        return
    draft = json.loads(reservation["body"])
    lock = draft["pair"]
    if draft.get("owner_run_id") != int(os.environ["GITHUB_RUN_ID"]) or draft.get("builder_sha") != builder_sha:
        raise ValueError("Publication must use the build run that owns this draft")
    if any(metadata["pair"].get(key) != lock[key] for key in (
            "source", "chrome_version", "chromium_revision", "chromium_deps_blob",
            "milestone", "skia_release_tag", "built_skia", "built_dawn", "v8",
            "skia_lock_digest")):
        raise ValueError("Built artifacts disagree with the reserved Chrome Stable pin")
    notes = (directory / "RELEASE_NOTES.md").read_text()
    if lock.get("release_reason"):
        notes += f"\n**Reason for this release:** {lock['release_reason']}\n"
    if draft.get("superseded_pins"):
        notes += "\n**Replaced build pins:**\n"
        for item in draft["superseded_pins"]:
            notes += f"- `{item['pair']['v8']}` (run {item['run_id']}): {item['reason']}\n"
    paths = sorted([*directory.glob("*.zip"), *directory.glob("*.json")])
    local = {path.name: (path, sha256_file(path)) for path in paths}
    gh = Gh(repo)
    release_id = reservation["id"]
    original_body = reservation["body"]
    # GitHub can leave a zero-byte starter after a failed upload. Remove only
    # starters for expected files on this still-private draft.
    for asset in reservation["assets"]:
        if asset["name"] in local and asset.get("state") == "starter" and asset["size"] == 0:
            gh._run("api", "--method", "DELETE", f"repos/{repo}/releases/assets/{asset['id']}")
    reservation = reserved_release(repo, tag)
    if not reservation["draft"] or reservation["id"] != release_id or reservation["body"] != original_body:
        raise ValueError("The draft reservation changed before upload")
    existing = existing_assets(gh, tag, reservation)
    if set(existing) - set(local):
        raise ValueError("Unexpected assets on the canonical draft")
    actions = plan(local, existing)
    if any(action.kind == REFUSE for action in actions):
        raise ValueError("Draft asset changed; resume using the original release-set artifact")
    for action in actions:
        if action.kind == UPLOAD:
            gh.upload(tag, action.path)
    reservation = reserved_release(repo, tag)
    actual = {a["name"]: a.get("digest") for a in reservation["assets"]}
    if (not reservation["draft"] or reservation["id"] != release_id
            or reservation["body"] != original_body or actual != {
            name: "sha256:" + digest for name, (_, digest) in local.items()}):
        raise ValueError("Canonical draft assets have not verified")
    verify_tag(repo, tag, builder_sha, allow_missing=True)
    result = api(f"repos/{repo}/releases/{reservation['id']}", "PATCH", {
        "draft": False, "name": title, "body": notes, "target_commitish": builder_sha})
    if result["draft"] or result["tag_name"] != tag:
        raise ValueError("Could not verify canonical publication")
    verify_tag(repo, tag, builder_sha)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skia-release")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--retry-reason", default="")
    parser.add_argument("--refresh-failed-pin", action="store_true")
    args = parser.parse_args()
    coordinate(os.environ["GITHUB_REPOSITORY"], args.skia_release, args.dry_run,
               args.retry_reason, args.refresh_failed_pin)
