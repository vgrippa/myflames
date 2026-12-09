#!/usr/bin/env python3
"""Download the Microsoft Store package built for a release commit.

The Store signs whatever is uploaded to Partner Center, so the package must
come from the "Windows desktop" run of the release commit itself: a push to
master in this repository that succeeded. A pull_request run executes the pull
request's own workflow file, and a run of another commit built other code, so
neither is accepted. The script picks the run through the GitHub API (gh),
downloads its myflames-windows-x64-store artifact into a new folder and checks
the package against its .sha256, the Partner Center identity and the version
in the commit's apps/desktop/package.json.

    python3 scripts/fetch_store_package.py <full commit SHA> <new folder>

Exit 0 with the package path and SHA-256; 1 when no run or package qualifies;
2 for a usage error.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile

REPOSITORY = "vgrippa/myflames"
WORKFLOW_FILE = "windows-desktop.yml"
ARTIFACT = "myflames-windows-x64-store"
IDENTITY = {
    "Name": "ViniciusGrippa.myflames",
    "Publisher": "CN=35BCFD17-431E-4B7E-96F0-26EA1AB52B4E",
    "ProcessorArchitecture": "x64",
}
MANIFEST = "{http://schemas.microsoft.com/appx/manifest/foundation/windows10}"


class Refused(Exception):
    """No run or package qualifies; the message says why."""


def select_run(runs, commit):
    """The newest successful push run on master in this repository for commit."""
    qualifying = [
        run for run in runs
        if run.get("head_sha") == commit
        and run.get("event") == "push"
        and run.get("head_branch") == "master"
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
        and (run.get("repository") or {}).get("full_name") == REPOSITORY
        and (run.get("head_repository") or {}).get("full_name") == REPOSITORY
    ]
    if not qualifying:
        raise Refused("no successful push run of %s on master for %s; merge the release and let it build first"
                      % (WORKFLOW_FILE, commit))
    return max(qualifying, key=lambda run: (run.get("run_number", 0), run.get("run_attempt", 0)))


MASTER_REF = "refs/heads/master"


def check_on_master(api_json, commit):
    """Refuse unless commit is master itself or an ancestor of it; returns master's SHA.

    A run's head_branch "master" is also what a tag named master produces, so the
    exact branch ref is read and GitHub's compare API must report commit as the
    merge base of commit...master (status ahead or identical). api_json(endpoint)
    returns the parsed JSON of `gh api <endpoint>`.
    """
    ref = api_json("repos/%s/git/ref/heads/master" % REPOSITORY)
    obj = ref.get("object") if isinstance(ref, dict) else None
    master_sha = obj.get("sha") if isinstance(obj, dict) else None
    if (not isinstance(ref, dict) or ref.get("ref") != MASTER_REF
            or not isinstance(obj, dict) or obj.get("type") != "commit"
            or not isinstance(master_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", master_sha)):
        raise Refused("cannot read %s of %s" % (MASTER_REF, REPOSITORY))
    compare = api_json("repos/%s/compare/%s...%s" % (REPOSITORY, commit, master_sha))
    status = compare.get("status") if isinstance(compare, dict) else None
    base = compare.get("merge_base_commit") if isinstance(compare, dict) else None
    base_sha = base.get("sha") if isinstance(base, dict) else None
    if status not in ("ahead", "identical") or base_sha != commit:
        raise Refused("commit %s is not on master (compare with master %s: %s); a run on a tag named master "
                      "does not qualify" % (commit, master_sha[:12], status if isinstance(status, str) else "unknown"))
    return master_sha


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def check_package(folder, version):
    """The one package and checksum the artifact holds, checked; returns (path, sha256)."""
    expected = "myflames-%s-windows-x64-store.appx" % version
    names = sorted(os.listdir(folder))
    if names != [expected, expected + ".sha256"]:
        raise Refused("expected only %s and its .sha256 in %s, found %r" % (expected, folder, names))
    package = os.path.join(folder, expected)
    digest = sha256_file(package)
    with open(package + ".sha256", "rb") as handle:
        recorded = handle.read()
    if recorded != ("%s  %s\n" % (digest, expected)).encode("ascii"):
        raise Refused("%s.sha256 does not match the package (sha256 %s)" % (expected, digest))
    with zipfile.ZipFile(package) as archive:
        names = set(archive.namelist())
        if "AppxSignature.p7x" in names:
            raise Refused("the package is already signed; the Store signs it at certification")
        root = ET.fromstring(archive.read("AppxManifest.xml"))
    identity = root.find(MANIFEST + "Identity")
    wanted = dict(IDENTITY, Version=version + ".0")
    for key, value in wanted.items():
        found = identity.get(key) if identity is not None else None
        if found != value:
            raise Refused("package Identity %s is %r, expected %r" % (key, found, value))
    return package, digest


def run_json(command):
    return json.loads(subprocess.run(command, check=True, capture_output=True, text=True).stdout)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or not re.fullmatch(r"[0-9a-f]{40}", args[0]):
        print("usage: fetch_store_package.py <full 40-character commit SHA> <new folder>", file=sys.stderr)
        return 2
    commit, folder = args
    if os.path.exists(folder) and os.listdir(folder):
        print("refused: %s is not empty; give a new folder" % folder, file=sys.stderr)
        return 2
    downloaded = False
    try:
        package_json = subprocess.run(["git", "show", commit + ":apps/desktop/package.json"],
                                      check=True, capture_output=True, text=True).stdout
        version = json.loads(package_json)["version"]
        check_on_master(lambda endpoint: run_json(["gh", "api", endpoint]), commit)
        runs = run_json(["gh", "api", "repos/%s/actions/workflows/%s/runs?head_sha=%s&event=push&branch=master&per_page=100"
                         % (REPOSITORY, WORKFLOW_FILE, commit)])["workflow_runs"]
        run = select_run(runs, commit)
        os.makedirs(folder, exist_ok=True)
        downloaded = True
        subprocess.run(["gh", "run", "download", str(run["id"]), "-R", REPOSITORY, "-n", ARTIFACT, "-D", folder], check=True)
        package, digest = check_package(folder, version)
    except (Refused, subprocess.CalledProcessError, OSError) as error:
        if isinstance(error, subprocess.CalledProcessError):
            reason = "%s failed: %s" % (" ".join(error.cmd[:3]), (error.stderr or "").strip()[:300])
        elif isinstance(error, OSError) and not isinstance(error, Refused):
            reason = "cannot run %s: %s" % (getattr(error, "filename", None) or "a tool", error.strerror or error)
        else:
            reason = str(error)
        # A refused package must not stay where someone could upload it by hand:
        # the folder was new or empty, so all of it goes.
        if downloaded:
            shutil.rmtree(folder, ignore_errors=True)
            reason += "; the download was deleted"
        print("refused: %s" % reason, file=sys.stderr)
        return 1
    print("run %s (push to master, %s): %s" % (run["id"], commit[:12], run.get("html_url", "")))
    print("%s  sha256 %s" % (package, digest))
    return 0


if __name__ == "__main__":
    sys.exit(main())
