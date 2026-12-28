#!/usr/bin/env python3
"""Stage a commit-pinned CI IPA, never sign or install it.

Requires an existing authenticated gh CLI for CI mode. Local inspection does
not require gh. Explicit version and bundle identity are required in both
modes. The result is an unsigned-candidate receipt, NOT an install receipt.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import plistlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZipFile

REPO = "fx564286/sidestore-auto-refresh"
WORKFLOW = ".github/workflows/scarlet-paired-engines-build.yml"
ARTIFACT = "Scarlet-Paired-Engines-UNSIGNED-DIAGNOSTIC-ONLY"
IPA_NAME = "Scarlet-LiveContainer+SideStore-ENGINES-UNSIGNED.ipa"


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def inspect_ipa(path: Path, bundle_id: str, build_version: str) -> dict:
    with ZipFile(path) as z:
        names = z.namelist()
        require(len(names) == len(set(names)), "duplicate ZIP entries")
        require(z.testzip() is None, "IPA CRC failure")
        roots = [n for n in names
                 if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", n)]
        require(len(roots) == 1, "expected exactly one host application")
        root = roots[0].rsplit("/", 1)[0]
        host = plistlib.loads(z.read(roots[0]))
        require(host.get("CFBundleIdentifier") == bundle_id, "unexpected bundle ID")
        require(str(host.get("CFBundleVersion")) == build_version, "unexpected build version")
        require(root + "/" + str(host.get("CFBundleExecutable")) in names,
                "missing host executable")
        ext = root + "/PlugIns/LiveProcess.appex"
        require(ext + "/Info.plist" in names, "missing LiveProcess")
        ext_info = plistlib.loads(z.read(ext + "/Info.plist"))
        require(ext + "/" + str(ext_info.get("CFBundleExecutable")) in names,
                "missing LiveProcess executable")
        framework = root + "/Frameworks/SideStoreApp.framework"
        require(framework + "/Info.plist" in names, "missing embedded SideStore")
        fw_info = plistlib.loads(z.read(framework + "/Info.plist"))
        require(framework + "/" + str(fw_info.get("CFBundleExecutable")) in names,
                "missing embedded SideStore executable")
        require(root + "/Frameworks/SideStoreSupport.framework/Info.plist" in names,
                "missing SideStoreSupport framework")
        profiles = sum(n.endswith("/embedded.mobileprovision") for n in names)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"bundle_id": bundle_id, "build_version": build_version,
            "sha256": digest, "size_bytes": path.stat().st_size,
            "liveprocess_present": True, "embedded_sidestore_present": True,
            "embedded_profile_count": profiles,
            "signing_verified": False, "installation_verified": False}


def gh_json(*args: str) -> dict:
    return json.loads(subprocess.check_output(["gh", "api", *args], timeout=60))


def validate_run(run: dict, run_id: int, sha: str) -> None:
    require(run.get("id") == run_id, "run ID mismatch")
    require(run.get("head_sha") == sha, "run commit mismatch")
    require(run.get("path", "").split("@", 1)[0] == WORKFLOW, "wrong workflow")
    require(run.get("status") == "completed" and run.get("conclusion") == "success",
            "run did not succeed")


def stage(run_id: int, sha: str, output: Path, bundle_id: str, build_version: str) -> dict:
    require(re.fullmatch(r"[0-9a-f]{40}", sha) is not None, "full commit SHA required")
    require(run_id > 0, "invalid run ID")
    run = gh_json(f"repos/{REPO}/actions/runs/{run_id}")
    validate_run(run, run_id, sha)
    response = gh_json(f"repos/{REPO}/actions/runs/{run_id}/artifacts",
                       "-f", f"name={ARTIFACT}", "--method", "GET")
    eligible = [a for a in response.get("artifacts", [])
                if a.get("name") == ARTIFACT and not a.get("expired")]
    require(len(eligible) == 1, "expected one unexpired exact artifact")
    require(not output.exists(), "output already exists; refuses overwrite")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".scarlet-stage-", dir=output.parent) as td:
        stage_dir = Path(td) / "download"
        stage_dir.mkdir()
        subprocess.run(["gh", "run", "download", str(run_id), "--repo", REPO,
                        "--name", ARTIFACT, "--dir", str(stage_dir)],
                       check=True, timeout=600)
        candidates = list(stage_dir.rglob(IPA_NAME))
        require(len(candidates) == 1, "expected exactly one named IPA")
        candidate = candidates[0]
        receipt = inspect_ipa(candidate, bundle_id, build_version)
        receipt.update({"run_id": run_id, "head_sha": sha,
                        "artifact_id": eligible[0]["id"], "artifact_name": ARTIFACT})
        final = Path(td) / "candidate"
        final.mkdir()
        shutil.copyfile(candidate, final / IPA_NAME)
        (final / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
        final.rename(output)
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--ipa", type=Path)
    mode.add_argument("--run-id", type=int)
    parser.add_argument("--sha")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--bundle-id", required=True)
    parser.add_argument("--build-version", required=True)
    args = parser.parse_args()
    if args.ipa is not None:
        receipt = inspect_ipa(args.ipa, args.bundle_id, args.build_version)
    else:
        if not args.sha or args.output is None:
            parser.error("--run-id requires --sha and --output")
        receipt = stage(args.run_id, args.sha, args.output,
                        args.bundle_id, args.build_version)
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
