#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The pr-merge-audit Authors
#
# pr-merge-audit: merge-test every open pull request of a repository together, isolate
# conflicts and failing combinations, and publish a deterministic Markdown report.
# Project home: https://github.com/jacob-adm/pr-merge-audit

"""Merge-test the open pull requests of a repository and report how they combine.

Needs only the Python standard library (3.9+) and git (2.38+, for `git merge-tree --write-tree`).

    pr_merge_audit.py --config config.json snapshot                                # network: freeze PR heads
    pr_merge_audit.py --config config.json build --snapshot snapshots/DATE.json    # offline; runs PR code
        [--emit-branch refs/heads/NAME --emit-repo CLONE]                          # keep the merged build as a branch
    pr_merge_audit.py report --results results/DATE.json [--out report.md]
    pr_merge_audit.py verify --results results/DATE.json --golden report.md

Only `snapshot` uses the network (a GitHub-compatible API). The same snapshot, config and machine
give the same report.
"""

# Standard library only, by design: the tool must install and run anywhere Python 3.9+ does.
import argparse
import concurrent.futures
import datetime
import difflib
import json
import os
import platform
import re
import shutil
import signal
import stat
import statistics
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath, PureWindowsPath

__version__ = "2.3.0"

# Fixed identity, dates and config for every git call, so merge commits (and therefore
# results) are reproducible and the operator's own git configuration never applies.
GIT_ENV = {
    "GIT_AUTHOR_NAME": "audit",
    "GIT_AUTHOR_EMAIL": "audit@localhost",
    "GIT_COMMITTER_NAME": "audit",
    "GIT_COMMITTER_EMAIL": "audit@localhost",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000",
    "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}
# Fixed locale, time zone and hash seed for test runs, so output is comparable between runs.
TEST_ENV = {
    "LANG": "C",
    "LC_ALL": "C",
    "TZ": "UTC",
    "PYTHONHASHSEED": "0",
    "PYTHONDONTWRITEBYTECODE": "1",
}
# File that identifies a directory as a disposable build workspace; nothing else is ever deleted.
MARKER = ".audit-workspace"
# First git release with `git merge-tree --write-tree`, used for conflict detection.
MIN_GIT = (2, 38)
# Upper bound on captured test output per run, so a noisy suite cannot exhaust memory.
OUTPUT_CAP = 4 * 1024 * 1024
# The only caller environment variables passed to subprocesses: enough to find tools and reach
# the network, nothing that carries credentials.
PASS_ENV = ("PATH", "SYSTEMROOT", "PATHEXT", "COMSPEC", "SYSTEMDRIVE", "WINDIR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
            "http_proxy", "https_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR")
# Every command after the snapshot (setup, tests, probes) runs without network unless the config
# says `"network": "allowed"`. macOS: a sandbox profile that refuses outbound connections except to
# localhost, and the system name resolver, so neither connections nor name lookups leave the machine.
MACOS_NO_NETWORK = ('(version 1)(allow default)'
                    '(deny network-outbound (remote ip "*:*"))'
                    '(allow network-outbound (remote ip "localhost:*"))'
                    '(deny network-outbound (remote unix-socket (path-literal "/private/var/run/mDNSResponder")))')
# Linux: run the command in a new user and network namespace that holds only loopback, as the same
# user, then exec it. Needs unprivileged user namespaces; exits 125 with the reason when refused.
LINUX_NO_NETWORK = r"""
import ctypes, fcntl, os, socket, struct, sys
libc = ctypes.CDLL(None, use_errno=True)
uid, gid = os.getuid(), os.getgid()
if libc.unshare(0x10000000 | 0x40000000) != 0:  # CLONE_NEWUSER | CLONE_NEWNET
    sys.stderr.write("unshare: %s\n" % os.strerror(ctypes.get_errno()))
    sys.exit(125)
for name, text in (("setgroups", "deny"), ("uid_map", "%d %d 1" % (uid, uid)),
                   ("gid_map", "%d %d 1" % (gid, gid))):
    with open("/proc/self/" + name, "w") as f:
        f.write(text)
s = socket.socket()
flags = struct.unpack("16sH14x", fcntl.ioctl(s, 0x8913, struct.pack("16sH14x", b"lo", 0)))[1]
fcntl.ioctl(s, 0x8914, struct.pack("16sH14x", b"lo", flags | 1))  # loopback up, so localhost works
s.close()
os.execvp(sys.argv[1], sys.argv[1:])
"""
# Exits 0 when no outside address can be reached (IPv4 or IPv6 documentation addresses: a UDP
# connect only looks up a route and sends nothing), 1 when one can.
NO_ROUTE_CHECK = """
import socket, sys
for family, addr in ((socket.AF_INET, ("192.0.2.1", 9)), (socket.AF_INET6, ("2001:db8::1", 9))):
    try:
        s = socket.socket(family, socket.SOCK_DGRAM)
        s.connect(addr)
    except OSError:
        continue
    sys.exit(1)
"""


def load_config(path, merge_only=False, runs_tests=True):
    """Read and validate the project configuration, then fill in defaults.

    Exits with a message on invalid input, so a misconfiguration fails before any work starts.
    With `merge_only`, nothing is run: no test command is needed and probes are dropped.
    With `runs_tests` false (snapshot), a missing test command is allowed; one that is given is checked.
    """
    # Parse the JSON configuration file.
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    cfg["merge_only"] = bool(merge_only)
    if merge_only:
        cfg["_probes_dropped"] = len(cfg.get("probes", []))
        cfg.update(test_cmd=["(none)"], probes=[])
        cfg.pop("setup_cmd", None)
    # The test command is the only mandatory setting, for the commands that run tests.
    if not cfg.get("test_cmd") and runs_tests:
        sys.exit(f"{path}: test_cmd is required (or run build with --merge-only)")
    if "test_cmd" in cfg and not argv_list(cfg["test_cmd"]):
        sys.exit(f"{path}: test_cmd must be a non-empty list of string arguments")
    # Every probe must say how to run it.
    for probe in cfg.get("probes", []):
        if not probe.get("cmd"):
            sys.exit(f"{path}: probe {probe.get('name')!r} needs a cmd")
        if not argv_list(probe["cmd"]):
            sys.exit(f"{path}: probe {probe.get('name')!r}: cmd must be a non-empty list of string arguments")
    # Numbers that size the run must be positive; bool is excluded, as JSON true is not a count.
    for key, kinds in (("workers", (int,)), ("test_timeout", (int, float))):
        value = cfg.get(key, 1)
        if isinstance(value, bool) or not isinstance(value, kinds) or value <= 0:
            sys.exit(f"{path}: {key} must be a positive number, not {value!r}")
    # Output patterns are read through their first group, so each must compile and have one.
    for key in ("failure_pattern", "count_pattern", "skipped_pattern", "message_pattern"):
        if cfg.get(key):
            try:
                groups = re.compile(cfg[key]).groups
            except (re.error, TypeError) as exc:
                sys.exit(f"{path}: {key} is not a valid regular expression: {exc}")
            if groups < 1:
                sys.exit(f"{path}: {key} needs a capturing group, read as group 1")
    # Defaults: the current interpreter, a tests/ directory, a 30-minute run limit, 4 workers.
    cfg.setdefault("python", sys.executable)
    cfg.setdefault("test_prefix", "tests/")
    cfg.setdefault("test_files", "^" + re.escape(cfg["test_prefix"]))
    cfg.setdefault("test_timeout", 1800)
    cfg.setdefault("workers", 4)
    cfg.setdefault("order", [])
    # JSON object keys are strings; PR numbers are used as integers everywhere else.
    for key in ("exclude", "duplicates", "features"):
        cfg[key] = {int(k): v for k, v in cfg.get(key, {}).items()}
    # PRs allowed to change code without changing tests.
    cfg["no_tests_ok"] = set(cfg.get("no_tests_ok", []))
    # Optional sections default to empty.
    cfg.setdefault("probes", [])
    cfg.setdefault("pass_env", [])
    cfg.setdefault("env", {})
    # Validate the environment settings, since they are passed straight to subprocesses.
    if not (isinstance(cfg["pass_env"], list) and all(isinstance(k, str) for k in cfg["pass_env"])):
        sys.exit(f"{path}: pass_env must be a list of variable names")
    if not (isinstance(cfg["env"], dict) and all(isinstance(v, str) for v in cfg["env"].values())):
        sys.exit(f"{path}: env must map variable names to strings")
    # A setup command, when present, must be an argument list.
    if "setup_cmd" in cfg and not (isinstance(cfg["setup_cmd"], list) and cfg["setup_cmd"]):
        sys.exit(f"{path}: setup_cmd must be a non-empty list of arguments")
    # Probe files are resolved relative to the configuration file.
    cfg["_dir"] = Path(path).resolve().parent
    return cfg


def argv_list(value):
    """Whether `value` is a non-empty JSON list of strings, the form of every command."""
    return isinstance(value, list) and bool(value) and all(isinstance(a, str) for a in value)


def fill(args, **values):
    """Replace `{name}` placeholders by plain substitution, so other braces in arguments are left alone."""
    # Substitute each placeholder in each argument; Path values use forward slashes everywhere.
    out = []
    for a in args:
        for k, v in values.items():
            a = a.replace("{" + k + "}", v.as_posix() if isinstance(v, Path) else str(v))
        out.append(a)
    return out


def base_env():
    """Only the variables a subprocess needs, so the caller's GIT_*, tokens and the like stay out."""
    return {k: os.environ[k] for k in PASS_ENV if k in os.environ}


def windows_job(proc):
    """Put `proc` in a Windows job object, so its whole process tree can be stopped later,
    including children whose parent has already exited. Returns None if that is not possible."""
    import ctypes
    from ctypes import wintypes
    # Declare the Win32 signatures used, so handles are passed at full width on 64-bit Windows.
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    # Create an anonymous job and attach the test process to it.
    job = k32.CreateJobObjectW(None, None)
    if job and k32.AssignProcessToJobObject(job, int(proc._handle)):
        return job
    # Assignment failed: release the job and fall back to stopping the single process, and say so,
    # since processes the tests start in the background may then outlive the run.
    if job:
        k32.CloseHandle(wintypes.HANDLE(job))
    print(f"warning: could not put test process {proc.pid} in a job object (error {ctypes.get_last_error()}); "
          "processes it starts may survive the run", file=sys.stderr)
    return None


def stop_windows_job(job):
    """Terminate every process in a Windows job object and release its handle."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    # Stop every process in the job, then release it.
    k32.TerminateJobObject(job, 1)
    k32.CloseHandle(job)


def write_text(path, text):
    """Write UTF-8 with LF line ends on every platform, so results and reports are identical."""
    # Explicit encoding and newline override the platform defaults.
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def remove_tree(path, strict=False):
    """Delete a directory tree. Windows refuses to delete read-only files, which git creates
    for its objects, so those are made writable and tried again."""
    def retry(func, p, _exc):
        """Clear the read-only flag on the failing path and repeat the failed operation."""
        os.chmod(p, stat.S_IWRITE)
        func(p)
    # Python 3.12 renamed the callback; keep both versions supported.
    hook = {"onexc": retry} if sys.version_info >= (3, 12) else {"onerror": retry}
    # Delete the tree; a remaining failure is ignored unless the caller requires success.
    try:
        shutil.rmtree(path, **hook)
    except OSError:
        if strict:
            raise


def git(repo, *args, check=True, binary=False, data=None, env=None):
    """Run git in `repo` with the fixed environment; raise on failure unless `check` is False.

    Hooks and filesystem monitors are disabled, so repository content cannot run code here.
    `data` is sent to standard input; `env` replaces the fixed environment for that one call.
    """
    # Minimal environment plus the fixed git identity, unless the caller supplies one.
    env = env or dict(base_env(), **GIT_ENV)
    # gc.auto=0: parallel jobs merge in worktrees of one repository; a background gc must not race them.
    argv = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", "-c", "gc.auto=0", *args]
    text = {} if binary else {"encoding": "utf-8", "errors": "replace"}  # not the locale's code page
    # Capture output; raise with git's own message when the command fails and `check` is set.
    r = subprocess.run(argv, cwd=repo, env=env, capture_output=True, input=data, **text)
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r


def git_version(text):
    """(major, minor) from `git --version` output, (0, 0) if it has none."""
    # Extract the first major.minor pair, e.g. 2.50 from `git version 2.50.1`.
    m = re.search(r"(\d+)\.(\d+)", text)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def check_git():
    """Exit early with a clear message if git is missing or older than MIN_GIT."""
    try:
        # Query the installed git; a missing executable counts as no git.
        found = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip()
    except OSError:
        found = ""
    # Compare against the minimum supported release.
    if git_version(found) < MIN_GIT:
        sys.exit(f"git {MIN_GIT[0]}.{MIN_GIT[1]} or later is needed (for `git merge-tree --write-tree`); "
                 f"found: {found or 'no git on PATH'}")


def check_snapshot(snap):
    """Stop before any work if the snapshot has malformed commit ids or a PR number twice."""
    base = str(snap.get("base_sha", ""))
    # One id length for every commit: 40 hex digits (SHA-1) or 64 (SHA-256), lowercase as git prints.
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base):
        sys.exit(f"snapshot: base_sha {base!r} is not a full commit id")
    seen = set()
    for p in snap["prs"]:
        n = p.get("number")
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            sys.exit(f"snapshot: PR number {n!r} is not a positive integer")
        if n in seen:
            sys.exit(f"snapshot: PR #{n} is listed twice")
        seen.add(n)
        if not re.fullmatch(r"[0-9a-f]{%d}" % len(base), str(p.get("head", ""))):
            sys.exit(f"snapshot: PR #{n} head {p.get('head')!r} is not a full commit id like base_sha")


def probe_dest(cfg, probe):
    """Where a probe file goes in the target: its `dest`, or `test_prefix` + `audit_probe_` + its name."""
    return Path(probe.get("dest") or Path(cfg["test_prefix"]) / ("audit_probe_" + Path(probe["file"]).name))


def relative_inside(rel):
    """Whether `rel` names a file below a directory on every platform: not absolute, no drive, no '..'."""
    # Judge the path both ways, so a config written on one platform is safe on the other.
    for pure in (PurePosixPath(str(rel)), PureWindowsPath(str(rel))):
        if pure.is_absolute() or pure.drive or pure.root or ".." in pure.parts or not pure.parts:
            return False
    return True


def check_probes(cfg, snap):
    """Stop before any test runs if a probe names a missing file or a target not in the snapshot."""
    # PR numbers in the snapshot, the only valid PR targets.
    numbers = {p["number"] for p in snap["prs"]}
    for probe in cfg["probes"]:
        # The probe file must exist next to the configuration.
        if not (cfg["_dir"] / probe["file"]).is_file():
            sys.exit(f"probe {probe['name']!r}: file {probe['file']} not found next to the config")
        if not probe.get("targets"):
            sys.exit(f"probe {probe['name']!r}: no targets; list \"base\" and/or PR numbers")
        # The destination must stay inside the tested copy.
        rel = probe_dest(cfg, probe)
        if not relative_inside(rel):
            sys.exit(f"probe {probe['name']!r}: dest {rel.as_posix()!r} must be a relative path inside the target, without '..'")
        # Each target must be the base or a PR in this snapshot.
        for target in probe["targets"]:
            if target != "base" and target not in numbers:
                sys.exit(f"probe {probe['name']!r}: target {target!r} is neither \"base\" nor an open PR in the snapshot")


# ---------------------------------------------------------------- snapshot


def api(cfg, path):
    """GET a GitHub-compatible REST endpoint and return the decoded JSON.

    HTTP and network errors end the run with an actionable message, including rate-limit reset times.
    """
    # Build the request against the configured API root, asking for the GitHub JSON media type.
    req = urllib.request.Request(cfg["api"].rstrip("/") + path)
    req.add_header("Accept", "application/vnd.github+json")
    # Authenticate when a token is available; otherwise use anonymous, rate-limited access.
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        # Unredirected, so the token is never sent on to another host.
        req.add_unredirected_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode())
    # HTTP error: explain rate limiting when that is the cause, then stop.
    except urllib.error.HTTPError as exc:
        hint = ""
        if exc.code == 429 or (exc.code == 403 and exc.headers.get("X-RateLimit-Remaining") == "0"):
            hint = "; API rate limit reached"
            reset = exc.headers.get("X-RateLimit-Reset", "")
            if reset.isdigit():
                at = datetime.datetime.fromtimestamp(int(reset), datetime.timezone.utc)
                hint += f" (resets {at:%Y-%m-%d %H:%M} UTC)"
            if not token:
                hint += "; set GITHUB_TOKEN for a higher limit"
        sys.exit(f"{req.full_url}: HTTP {exc.code} {exc.reason}{hint}")
    # Network error (DNS, TLS, connection): stop with the reason.
    except urllib.error.URLError as exc:
        sys.exit(f"{req.full_url}: {exc.reason}")


def required_status(cfg, sha):
    """State of the configured required check on `sha`: SUCCESS, FAILURE, PENDING, MISSING, etc.

    Looks at commit statuses first, then at check runs, since projects use either mechanism.
    """
    # No required check configured: every PR counts as passing.
    name = cfg.get("required_status")
    if not name:
        return "SUCCESS"
    # Commit statuses (the older API, used by many CLA and CI bots).
    combined = api(cfg, f"/repos/{cfg['repo']}/commits/{sha}/status?per_page=100")
    for s in combined.get("statuses", []):
        if s["context"] == name:
            return s["state"].upper()
    # Check runs (the newer API, used by GitHub Actions).
    runs = api(cfg, f"/repos/{cfg['repo']}/commits/{sha}/check-runs?check_name={urllib.parse.quote(name, safe='')}")
    # The API returns the most recent run first.
    for run in runs.get("check_runs", []):
        return (run.get("conclusion") or run.get("status") or "").upper()
    # Neither API reports the check on this commit.
    return "MISSING"


def cmd_snapshot(cfg, args):
    """`snapshot` command: freeze the open PRs against the base branch.

    Writes DATE.json (PR metadata) and DATE.bundle (every commit involved), so the build can be
    re-run offline and reproduced later, even after branches move or are deleted.
    """
    check_git()
    # The snapshot is named after its UTC date unless one is given.
    date = args.date or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    pulls, page = [], 1
    # Page through all open PRs; keep only those that target the configured base branch.
    while True:
        batch = api(cfg, f"/repos/{cfg['repo']}/pulls?state=open&per_page=100&page={page}")
        pulls += [p for p in batch if p["base"]["ref"] == cfg["base"]]
        if len(batch) < 100:
            break
        page += 1
    # A persistent bare cache makes repeated snapshots fetch only new objects.
    cache = Path(args.work) / "cache.git"
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        git(".", "init", "-q", "--bare", str(cache))
    # Drop refs from earlier snapshots, so closed PRs do not leak into this bundle.
    stale = git(cache, "for-each-ref", "--format=delete %(refname)", "refs/audit").stdout
    subprocess.run(["git", "update-ref", "--stdin"], cwd=cache, input=stale.encode(), check=True,
                   env=dict(base_env(), **GIT_ENV))
    # Fetch the base branch and every PR head into a private ref namespace.
    specs = [f"+refs/heads/{cfg['base']}:refs/audit/base"]
    specs += [f"+refs/pull/{p['number']}/head:refs/audit/pr/{p['number']}" for p in pulls]
    git(cache, "fetch", "-q", "--no-tags", cfg["remote"], *specs)
    # Record the exact base commit the PRs are measured against.
    base_sha = git(cache, "rev-parse", "refs/audit/base").stdout.strip()
    prs = []
    # One record per PR: its head commit, draft flag, required-check state and changed files.
    for p in sorted(pulls, key=lambda p: p["number"]):
        n = p["number"]
        head = git(cache, "rev-parse", f"refs/audit/pr/{n}").stdout.strip()
        files = names(git(cache, "diff", "--name-only", "-z", f"{base_sha}...{head}").stdout)
        prs.append({
            "number": n,
            "title": p["title"],
            "head": head,
            "draft": bool(p.get("draft")),
            "status": required_status(cfg, head),
            "files": sorted(files),
        })
    # Write the metadata and a bundle of every commit involved, then summarise.
    snap = {"date": date, "repo": cfg["repo"], "base_ref": cfg["base"], "base_sha": base_sha, "prs": prs}
    write_text(out / f"{date}.json", json.dumps(snap, indent=1, sort_keys=True) + "\n")
    git(cache, "bundle", "create", "-q", str((out / f"{date}.bundle").resolve()), "--glob=refs/audit")
    print(f"{out / date}.json: {len(prs)} open PRs against {cfg['base']} {base_sha[:7]}")


# ---------------------------------------------------------------- build


def names(z):
    """Split NUL-separated git output (from `-z`) into a list of paths."""
    return [x for x in z.split("\0") if x]


def absolute(name):
    """Whether an archive path is absolute on any platform: `/x`, `\\x`, `C:x` and `\\\\host\\x` all are.
    (`os.path.isabs` alone is not enough: on Windows with Python 3.13 it says no to `/x`.)"""
    return name.startswith(("/", "\\")) or bool(PureWindowsPath(name).drive) or os.path.isabs(name)


def safe_member(root, m):
    """Whether a tar member from `git archive` can be written under `root` without escaping it."""
    # Refuse absolute paths, parent-directory steps and special files (devices, FIFOs, hard links).
    parts = Path(m.name).parts
    if absolute(m.name) or ".." in parts or not (m.isfile() or m.isdir() or m.issym()):
        return False
    # A symlink may only point inside the export directory.
    if m.issym():
        target = os.path.normpath(os.path.join(os.path.dirname(m.name), m.linkname))
        if absolute(m.linkname) or target == ".." or target.startswith(".." + os.sep):
            return False
    # No directory on the way to the member may be a symlink.
    parent = root
    for part in parts[:-1]:
        parent = parent / part
        if parent.is_symlink():
            return False
    # Never write over an entry already there: on a case-insensitive disk, `t` after a link `T`
    # would otherwise be written through the link.
    dest = root / m.name
    if os.path.lexists(dest) and not (m.isdir() and dest.is_dir() and not dest.is_symlink()):
        return False
    return True


def prune_links(root):
    """Remove links that resolve outside `root`; the text check alone misses chains through other links."""
    # Resolve every link fully and delete those that end up outside the export.
    top = os.path.realpath(root)
    for d, dirs, files in os.walk(root):
        for name in dirs + files:
            p = os.path.join(d, name)
            if os.path.islink(p):
                real = os.path.realpath(p)
                if real != top and not real.startswith(top + os.sep):
                    os.unlink(p)


def scan(cfg, rc, out):
    """Outcome of a test run from its exit status and the configured output patterns.

    Patterns are optional; without them only the exit status counts. With `count_pattern` set,
    exit status 0 with no tests counted (an early exit, an empty run) is not a pass.
    """
    def first(key):
        """First capture group of the configured pattern `key`, or an empty string."""
        m = re.search(cfg[key], out, re.M) if cfg.get(key) else None
        return m.group(1).strip() if m else ""

    def number(key):
        """First integer in the capture of pattern `key`, or 0."""
        m = re.search(r"\d+", first(key))
        return int(m.group()) if m else 0

    # A run passes on exit status 0, and, when a count pattern is set, only if tests actually ran.
    ran = number("count_pattern")
    res = {"outcome": "pass" if rc == 0 and (ran or not cfg.get("count_pattern")) else "fail"}
    # Non-zero exit: collect the failing test names, or fall back to the exit status.
    if rc:
        found = [m.group(1) for m in re.finditer(cfg["failure_pattern"], out, re.M)] if cfg.get("failure_pattern") else []
        res["failures"] = sorted(set(found)) or [f"(exit status {rc})"]
        res["message"] = first("message_pattern")
    # Exit status 0 but no tests counted: an early exit or an empty run.
    elif res["outcome"] == "fail":
        res.update(failures=["(no tests ran)"], message="")
    # Record counts for the report.
    res["ran"] = ran
    res["skipped"] = number("skipped_pattern")
    return res


def setup_failure(rc, out):
    """Result for a run whose setup_cmd failed; the tests never ran."""
    # The last non-empty output line usually states why setup failed.
    lines = [x for x in out.splitlines() if x.strip()]
    detail = "timeout" if rc is None else f"exit status {rc}"
    return {"outcome": "fail", "failures": ["(setup failed)"],
            "message": f"setup_cmd {detail}" + (f": {lines[-1].strip()}" if lines else "")}


def read_capped(path):
    """Test output from `path`, keeping the head and tail when it exceeds OUTPUT_CAP."""
    # Small output is read whole; large output keeps the first and last halves of the cap.
    size = path.stat().st_size
    with open(path, "rb") as f:
        if size <= OUTPUT_CAP:
            data = f.read()
        else:
            data = f.read(OUTPUT_CAP // 2)
            f.seek(size - OUTPUT_CAP // 2)
            data += b"\n[output truncated]\n" + f.read()
    return data.decode("utf-8", "replace")


def classify(cfg, snap):
    """Split the snapshot into PRs to merge (in order) and PRs not tried, with the reason."""
    # Apply the rules in priority order; the first that matches decides why a PR is not tried.
    eligible, not_tried = [], []
    for p in snap["prs"]:
        n = p["number"]
        # A PR counts as tested if it changes a file that matches the test-file pattern.
        has_tests = any(re.search(cfg["test_files"], f) for f in p["files"])
        if n in cfg["exclude"]:
            reason, detail = "excluded", cfg["exclude"][n]
        elif cfg.get("required_status") and p["status"] != "SUCCESS":
            reason, detail = "status", p["status"].lower()
        elif p["draft"]:
            reason, detail = "draft", ""
        elif n in cfg["duplicates"]:
            reason, detail = "duplicate", cfg["duplicates"][n]
        elif n in cfg["features"]:
            reason, detail = "feature", cfg["features"][n]
        elif not has_tests and n not in cfg["no_tests_ok"] and not cfg.get("merge_only"):
            reason, detail = "no_tests", ""
        # No rule matched: the PR is eligible.
        else:
            eligible.append(n)
            continue
        # Keep the reason and detail for the report's Not tried section.
        not_tried.append({"pr": n, "reason": reason, "detail": detail})
    # Configured order first; every other PR follows in PR-number order.
    rank = {n: i for i, n in enumerate(cfg["order"])}
    eligible.sort(key=lambda n: (rank.get(n, len(rank)), n))
    return eligible, not_tried


class Workspace:
    """A private git repository holding the snapshot, plus helpers to merge, export and test.

    Shared by the worker threads of the follow-up phase; `lock` serialises worktree changes and
    run counting, and `local` records which phase each thread is working in.
    """
    def __init__(self, cfg, snap, bundle, work):
        """Create a fresh workspace under `work` and load the snapshot bundle into it."""
        # Paths, synchronisation primitives and per-phase counters.
        # A malformed snapshot is refused before anything is created.
        check_snapshot(snap)
        self.cfg, self.snap = cfg, snap
        self.work = Path(work).resolve()
        self.repo = self.work / "repo"
        self.lock = threading.Lock()
        self.local = threading.local()
        self.runs = {"sequence": 0, "swap": 0, "culprit": 0, "probe": 0}
        self.seconds = {k: [] for k in self.runs}  # duration of each test-suite run (setup included)
        # Clear a previous build, but only if it carries the workspace marker.
        if self.work.exists() and any(self.work.iterdir()):
            if not (self.work / MARKER).is_file():
                sys.exit(f"refusing to clear {self.work}: no {MARKER} marker, so not a build directory")
            remove_tree(self.work, strict=True)
        # Create the marker first, so a crashed build can still be cleared next time.
        self.repo.mkdir(parents=True)
        write_text(self.work / MARKER, "created by pr_merge_audit.py; deleted and recreated on each build\n")
        # A private repository, so PR code never touches the operator's own clones.
        git(self.repo, "init", "-q")
        # Overrides each commit's own .gitattributes, so a PR cannot drop files from the test copy.
        info = self.repo / ".git" / "info"
        info.mkdir(exist_ok=True)
        write_text(info / "attributes", "* -export-ignore -export-subst\n")
        # Load the frozen snapshot; no network access is needed from here on.
        git(self.repo, "fetch", "-q", str(Path(bundle).resolve()), "+refs/audit/*:refs/audit/*")
        # Commit ids for the base and each PR head.
        self.base = snap["base_sha"]
        self.heads = {p["number"]: p["head"] for p in snap["prs"]}
        # Every commit the snapshot names must be the one the bundle holds under that name.
        mismatch = self.bundle_mismatch()
        if mismatch:
            remove_tree(self.work)
            sys.exit(f"snapshot and bundle disagree: {mismatch}")

    def bundle_mismatch(self):
        """The first base or PR whose commit in the snapshot differs from the bundle's ref, else None."""
        # Every ref the bundle brought in, by name.
        out = git(self.repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/audit").stdout
        have = dict(line.split(" ", 1) for line in out.splitlines())
        want = [("base", "refs/audit/base", self.base)]
        want += [(f"PR #{n}", f"refs/audit/pr/{n}", head) for n, head in self.heads.items()]
        for what, ref, sha in want:
            if have.get(ref) != sha:
                return f"{what} is {sha} in the snapshot but {have.get(ref) or 'missing'} in the bundle ({ref})"
        return None

    def ref(self, n):
        """Commit for a target: the base, or the head of PR `n`."""
        return self.base if n == "base" else self.heads[n]

    def tree(self, name, commit):
        """Add a detached worktree at `commit` for one job; worktree changes are serialised."""
        path = self.work / "wt" / name
        with self.lock:
            git(self.repo, "worktree", "add", "-q", "--detach", str(path), commit)
        return path

    def drop(self, path):
        """Remove a job's worktree."""
        with self.lock:
            git(self.repo, "worktree", "remove", "--force", str(path), check=False)

    def merge(self, wt, n):
        """Merge PR `n` into worktree `wt`.

        Returns None on success; on a conflict, aborts the merge and returns the conflicting paths.
        """
        # Always create a merge commit, so each PR can be reverted as one unit later.
        r = git(wt, "merge", "-q", "--no-ff", "--no-edit", "-m", f"merge #{n}", self.heads[n], check=False)
        # Merge failed: list the conflicted paths, then restore the worktree.
        if r.returncode:
            files = names(git(wt, "diff", "--name-only", "-z", "--diff-filter=U").stdout)
            git(wt, "merge", "--abort", check=False)
            return sorted(files) or ["(merge failed)"]
        return None

    def conflicts(self, a, b):
        """Whether targets `a` and `b` have a text conflict, computed in memory without a worktree."""
        # Exit 0 means a clean merge, exit 1 means conflicts.
        r = git(self.repo, "merge-tree", "--write-tree", "--name-only", self.ref(a), self.ref(b), check=False)
        # A result (clean or conflicted) starts with the merged tree's id; anything else is an error,
        # including exit 1 for an unmergeable ref and 129 from a git without --write-tree.
        if r.returncode not in (0, 1) or not re.match(r"[0-9a-f]{40,64}$", r.stdout.split("\n", 1)[0]):
            raise RuntimeError(f"git merge-tree {a} {b} failed: {r.stderr.strip()}")
        # True when the two targets conflict.
        return r.returncode == 1

    def incomplete_checkout(self, commit):
        """What test runs of `commit` would lack: `git archive` leaves out submodules, and LFS files stay pointers."""
        missing = []
        # List every entry of the commit's tree.
        rows = [r for r in git(self.repo, "ls-tree", "-r", "-z", commit).stdout.split("\0") if r]
        # Mode 160000 marks a submodule (gitlink) entry.
        if any(r.startswith("160000 ") for r in rows):
            missing.append("submodules")
        # Any .gitattributes that routes files through the LFS filter means LFS content.
        for r in rows:
            meta, _, path = r.partition("\t")
            if path.rsplit("/", 1)[-1] == ".gitattributes" and meta.split()[1] == "blob":
                if re.search(r"\bfilter=lfs\b", git(self.repo, "cat-file", "blob", meta.split()[2]).stdout):
                    missing.append("Git LFS files")
                    break
        return missing

    def phase(self, name):
        """Record the current thread's phase, for per-phase run counts and timings."""
        self.local.phase = name

    def count(self):
        """Count one test-suite run against the current thread's phase."""
        with self.lock:
            self.runs[getattr(self.local, "phase", "sequence")] += 1

    def export(self, commit):
        """Copy of `commit`'s files, without .git, in a fresh temporary directory.

        PR code runs only here, so it cannot reach the shared repository's config, hooks or refs
        through the working tree.
        """
        # Fresh scratch area: src (the files), home and tmp (private to this run).
        scratch = Path(tempfile.mkdtemp(prefix="audit-run-"))
        root = scratch / "src"
        for d in (root, scratch / "home", scratch / "tmp"):
            d.mkdir()
        proc = None
        try:
            # Stream `git archive` and extract member by member, refusing anything that could escape `root`.
            proc = subprocess.Popen(["git", "-c", "core.hooksPath=" + os.devnull, "archive", "--format=tar", commit],
                                    cwd=self.repo, env=dict(base_env(), **GIT_ENV), stdout=subprocess.PIPE)
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                for m in tar:
                    if safe_member(root, m):
                        kw = {"filter": "fully_trusted"} if hasattr(tarfile, "fully_trusted_filter") else {}
                        tar.extract(m, root, **kw)
            # A failed archive is an error, not a partial copy.
            proc.stdout.close()
            if proc.wait():
                raise RuntimeError(f"git archive {commit} failed")
            # Second pass: remove symlinks that escape `root` through chains of other links.
            prune_links(root)
        # Never leave a half-built export behind, even on interrupt.
        except BaseException:
            # Stop and reap git archive too, so a failed extraction leaves no process behind.
            if proc:
                if proc.poll() is None:
                    proc.kill()
                proc.stdout.close()
                proc.wait()
            remove_tree(scratch)
            raise
        return scratch, root

    def run_in(self, scratch, root, argv):
        """Run `argv` in `root` with a private HOME and TMPDIR; output is kept on disk and capped.

        Variables named in `pass_env` are copied from the caller and `env` is applied last, so a
        toolchain that lives outside PATH (rustup, Go, a virtualenv) can still be reached.
        """
        # Build the run environment: minimal caller variables, fixed test settings, opted-in variables,
        # private home and temp directories, then explicit overrides from the configuration.
        env = dict(base_env(), **TEST_ENV)
        env.update({k: os.environ[k] for k in self.cfg.get("pass_env", []) if k in os.environ})
        env.update(HOME=str(scratch / "home"), TMPDIR=str(scratch / "tmp"))
        if os.name == "nt":  # where Windows programs look for the home and temp directories
            home, tmp = str(scratch / "home"), str(scratch / "tmp")
            env.update(USERPROFILE=home, APPDATA=home, LOCALAPPDATA=home, TEMP=tmp, TMP=tmp)
        env.update(self.cfg.get("env", {}))
        # Output goes to a file, not a pipe, so a chatty suite cannot block on a full buffer.
        log = scratch / "output.log"
        # Each run gets its own process group (POSIX) or job object (Windows), so the whole process
        # tree can be stopped when the run ends or times out.
        posix = hasattr(os, "killpg")
        # Without network unless the config allows it (see no_network); the prefix execs `argv`.
        argv = list(self.cfg.get("_net_prefix", [])) + list(argv)
        with open(log, "wb") as f:
            proc = subprocess.Popen(argv, cwd=root, env=env, stdout=f, stderr=subprocess.STDOUT,
                                    start_new_session=posix)
            job = None if posix else windows_job(proc)
            # Wait for the run, bounded by the configured timeout; None marks a timeout.
            try:
                rc = proc.wait(timeout=self.cfg["test_timeout"])
            except subprocess.TimeoutExpired:
                rc = None
            finally:
                # Also stop whatever the tests left running in the background.
                if posix:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                elif job:
                    stop_windows_job(job)
                else:
                    proc.kill()
                proc.wait()
        # Exit status (None on timeout) and the captured output.
        return rc, read_capped(log)

    def execute(self, scratch, root, argv):
        """Run `setup_cmd` (if configured), then `argv`, in the same copy.

        Returns (rc, output, setup_failed); a failed setup skips `argv`.
        """
        # Time the whole run, setup included, and file it under the current phase.
        start = time.monotonic()
        try:
            return self._execute(scratch, root, argv)
        finally:
            with self.lock:
                self.seconds[getattr(self.local, "phase", "sequence")].append(time.monotonic() - start)

    def _execute(self, scratch, root, argv):
        """Run `setup_cmd`, then `argv`; stop after a failed setup. See `execute`."""
        # Optional setup step, such as installing dependencies, in the same copy as the tests.
        setup = self.cfg.get("setup_cmd")
        if setup:
            rc, out = self.run_in(scratch, root, fill(setup, python=self.cfg["python"]))
            if rc != 0:
                return rc, out, True
        # Then the test command itself.
        rc, out = self.run_in(scratch, root, argv)
        return rc, out, False

    def test_once(self, wt, argv):
        """One test-suite run of the commit checked out in `wt`, in a fresh isolated copy."""
        # Count the run, export the worktree's commit and run in that copy.
        self.count()
        scratch, root = self.export(git(wt, "rev-parse", "HEAD").stdout.strip())
        try:
            rc, out, setup_failed = self.execute(scratch, root, argv)
        finally:
            remove_tree(scratch)
        # Translate the raw result into an outcome record.
        if setup_failed:
            return setup_failure(rc, out)
        if rc is None:
            return {"outcome": "fail", "failures": ["(timeout)"]}
        return scan(self.cfg, rc, out)

    def test(self, wt, argv=None):
        """Run the tests, re-running once on failure.

        A pass on the re-run is reported as `flaky`, with the first run's failures; two failures
        report the first run's result.
        """
        # Merge-only: a merge that succeeds is the whole test; nothing is exported or run.
        if self.cfg.get("merge_only"):
            return {"outcome": "pass", "ran": 0, "skipped": 0}
        # Default to the configured test command.
        argv = argv or fill(self.cfg["test_cmd"], python=self.cfg["python"])
        first = self.test_once(wt, argv)
        if first["outcome"] == "pass":
            return first
        # Failed once: re-run to tell a flaky suite from a real failure.
        second = self.test_once(wt, argv)
        if second["outcome"] == "pass":
            return dict(second, outcome="flaky", failures=first.get("failures", []))
        return first


def run_sequence(ws, seq):
    """Merge `seq` in order onto the base, keeping only PRs that merge and pass the tests."""
    ws.phase("sequence")
    # Start from the base and test it first; the build only proceeds if the base itself passes.
    wt = ws.tree("sequence", ws.base)
    steps, merged, final = [], [], ws.test(wt)
    base_result = final
    if base_result["outcome"] not in ("pass", "flaky"):
        ws.drop(wt)
        return steps, merged, ws.base, base_result, final
    # Each PR stays merged only if it merges cleanly and the tests pass; otherwise it is held for
    # the follow-up phase and the build continues without it.
    for n in seq:
        # Merge the next PR; a conflict leaves the build unchanged.
        files = ws.merge(wt, n)
        if files:
            steps.append({"pr": n, "outcome": "conflict", "files": files})
            continue
        # Test the build with this PR added.
        res = ws.test(wt)
        # Failing or flaky: drop the merge commit and hold the PR.
        if res["outcome"] != "pass":
            git(wt, "reset", "-q", "--hard", "HEAD~1")
            steps.append(dict(res, pr=n))
            continue
        # Passing: keep the merge and remember its commit for later reverts.
        commit = git(wt, "rev-parse", "HEAD").stdout.strip()
        merged.append({"pr": n, "commit": commit})
        steps.append({"pr": n, "outcome": "merged"})
        final = res
    # The tip is the combined build of every PR that merged.
    tip = git(wt, "rev-parse", "HEAD").stdout.strip()
    ws.drop(wt)
    return steps, merged, tip, base_result, final


def build_from(ws, name, prs):
    """Worktree with `prs` merged onto the base, skipping any that conflict."""
    wt = ws.tree(name, ws.base)
    # Merge the PRs in order; record which ones actually went in.
    used = [n for n in prs if ws.merge(wt, n) is None]
    return wt, used


def find_culprit(ws, n, seq, name):
    """A candidate for the PR in `seq` whose addition makes PR `n` fail its tests, found by bisection.

    Bisection assumes that once PR `n` fails with a prefix of `seq`, it fails with every longer one.
    A later PR can repair an earlier interaction, so the candidate is confirmed by testing it with
    PR `n` alone; `pair` holds that result, and only a failing pair names a culprit in the report.
    """
    ws.phase("culprit")
    def fails_with(k):
        """Whether PR `n` fails (or conflicts) when merged after the first `k` PRs of `seq`."""
        wt, used = build_from(ws, f"{name}-{k}", seq[:k])
        try:
            if ws.merge(wt, n):
                return "conflict"
            return ws.test(wt)["outcome"] not in ("pass", "flaky")
        finally:
            ws.drop(wt)

    # First, PR `n` on the base alone: if it already fails or conflicts there, no other PR is to blame.
    on_base = fails_with(0)
    if on_base == "conflict":
        return {"on_base": "conflict"}
    if on_base:
        return {"on_base": "fail"}
    # Then with every earlier PR: if it passes there, the failure needs the later state of the build.
    lo, hi = 0, len(seq)
    if not fails_with(hi):
        return {"on_base": "pass", "culprit": None}
    # Bisect for the smallest prefix of `seq` with which PR `n` fails.
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if fails_with(mid):
            hi = mid
        else:
            lo = mid
    # Confirm the finding: merge the culprit and PR `n` onto the base alone and test the pair.
    culprit = seq[hi - 1]
    wt, _ = build_from(ws, f"{name}-pair", [culprit])
    try:
        pair = {"outcome": "conflict"} if ws.merge(wt, n) else ws.test(wt)
    finally:
        ws.drop(wt)
    return {"on_base": "pass", "culprit": culprit, "pair": pair}


def swap(ws, n, merged, tip):
    """Revert the merged PRs that conflict with `n`, merge `n` and run the tests."""
    ws.phase("swap")
    # A PR that does not merge onto the base alone conflicts with the base, not with other PRs:
    # there is nothing to swap, and naming merged PRs as its blockers would be wrong.
    if ws.conflicts(n, "base"):
        return {"blockers": [], "outcome": "base_conflict"}
    # Blockers are the merged PRs that conflict with PR `n` on their own.
    blockers = [m["pr"] for m in merged if ws.conflicts(n, m["pr"])]
    # Work on a copy of the combined build.
    res = {"blockers": blockers}
    wt = ws.tree(f"swap-{n}", tip)
    try:
        # Revert blockers newest first, then merge PR `n` in their place.
        for m in reversed(merged):
            if m["pr"] in blockers and git(wt, "revert", "--no-edit", "-m", "1", m["commit"], check=False).returncode:
                git(wt, "revert", "--abort", check=False)
                return dict(res, outcome="revert_conflict")
        # The swap itself conflicts: report it as such.
        if ws.merge(wt, n):
            return dict(res, outcome="conflict")
        # Test the build with PR `n` in place of its blockers.
        res.update(ws.test(wt))
    finally:
        ws.drop(wt)
    # Tests still fail after the swap: look for the merged PR that breaks PR `n`.
    if res["outcome"] not in ("pass", "flaky"):
        # Search only among merged PRs that were not reverted.
        rest = [m["pr"] for m in merged if m["pr"] not in blockers]
        try:
            res["culprit"] = find_culprit(ws, n, rest, f"cul-swap-{n}")
        except Exception as exc:  # keep the finished swap test
            res["culprit"] = {"error": f"{type(exc).__name__}: {exc}"}
    return res


def place_probe(root, rel, data):
    """Write the probe file under `root`, refusing symlinks anywhere on the way and existing files."""
    # Refuse a destination outside `root` before creating anything.
    if not relative_inside(rel):
        return f"{rel}: not a relative path inside the target"
    # Create parent directories one by one, refusing any that is a symlink.
    path = root
    for part in Path(rel).parts[:-1]:
        path = path / part
        if path.is_symlink():
            return f"{rel}: a directory on the path is a symlink"
        path.mkdir(exist_ok=True)
    # Exclusive create and no-follow: never overwrite a file or write through a link the PR placed.
    # The parent, with every link resolved, must still be inside `root`.
    top = str(root.resolve())
    if os.path.commonpath([str((root / rel).parent.resolve()), top]) != top:
        return f"{rel}: resolves outside the target"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(root / rel, flags, 0o644)
    except OSError as exc:
        return f"{rel}: {exc.strerror}"
    # Write the probe's bytes as-is.
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return None


def run_probe(ws, probe, target):
    """Copy a probe test file into a target (the base or a PR) and run it there.

    Probes check a specific behaviour that the project's own tests may not cover.
    """
    ws.phase("probe")
    # Where the probe goes in the target, and its dotted module name for test runners that need one.
    rel = probe_dest(ws.cfg, probe)
    module = str(rel.with_suffix("")).replace(os.sep, ".")
    # Resolve the probe command's placeholders.
    argv = fill(probe["cmd"], python=ws.cfg["python"], dest=rel, module=module)
    row = {"probe": probe["name"], "target": target}
    # Export the target, add the probe, then run it.
    scratch, root = ws.export(ws.ref(target))
    try:
        refused = place_probe(root, rel, (ws.cfg["_dir"] / probe["file"]).read_bytes())
        if refused:
            return dict(row, outcome="error", message=refused)
        ws.count()
        rc, out, setup_failed = ws.execute(scratch, root, argv)
    finally:
        remove_tree(scratch)
    if setup_failed:
        return dict(row, outcome="fail", message=setup_failure(rc, out)["message"])
    if rc is None:
        return dict(row, outcome="fail", message="(timeout)")
    # Reduce the run to an outcome and a one-line message.
    res = scan(ws.cfg, rc, out)
    message = res.get("message") or ("(no tests ran)" if res.get("failures") == ["(no tests ran)"] else "")
    return dict(row, outcome=res["outcome"], message=message)


def tool_versions(cfg):
    """git, OS and (when used) Python versions, recorded so a report states its environment."""
    # git version and operating system always; Python only if a command uses it.
    gv = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip().split()[2]
    tools = {"git": gv, "os": platform.system()}
    cmds = [cfg["test_cmd"], cfg.get("setup_cmd") or []] + [p["cmd"] for p in cfg["probes"]]
    if any("{python}" in a for cmd in cmds for a in cmd):
        tools["python"] = subprocess.run([cfg["python"], "-c", "import platform;print(platform.python_version())"],
                                         capture_output=True, text=True).stdout.strip()
    return tools


def job_error(kind, n, exc):
    """The result recorded for a follow-up job that raised."""
    error = f"{type(exc).__name__}: {exc}"
    if kind == "swap":
        return {"blockers": [], "outcome": "error", "message": error}
    if kind == "culprit":
        return {"error": error}
    return {"probe": n[0], "target": n[1], "outcome": "error", "message": error}


def timing_summary(wall, seconds):
    """Wall time per phase and test-run durations, for sizing later builds. Never rendered in the report."""
    def stats(xs):
        """Count, total, median and maximum of a list of durations, in seconds."""
        xs = sorted(xs)
        return {"count": len(xs), "total": round(sum(xs), 1), "median": round(statistics.median(xs), 2) if xs else 0,
                "max": round(xs[-1], 2) if xs else 0}
    # Rounded, so results stay readable and stable.
    return {"wall_seconds": {k: round(v, 1) for k, v in wall.items()},
            "run_seconds": {k: stats(v) for k, v in seconds.items()}}


def check_emit(args, snap):
    """Validate `--emit-branch` and `--emit-repo` before any work; return the receiving git directory.

    The build's own repository is private and deleted afterwards, so the branch must go into a
    repository the operator names. Every refusal git would make when the branch is written at the
    end is checked here, so a long build is not wasted. Returns None when no branch is to be emitted.
    """
    # A repository without a branch to put in it is a usage mistake, not something to ignore.
    if args.emit_repo and not args.emit_branch:
        sys.exit("usage: --emit-repo needs --emit-branch, the branch to create there")
    # Nothing to check unless a branch was asked for.
    if not args.emit_branch:
        return None
    # The receiving repository is never guessed: it must be named explicitly.
    if not args.emit_repo:
        sys.exit("usage: --emit-branch needs --emit-repo, the local git repository that receives the branch")
    path = Path(args.emit_repo).resolve()
    if not path.is_dir():
        sys.exit(f"--emit-repo {path}: no such directory")
    # Resolve to the repository's git directory, as `git -C PATH` would find it; show git's own reason
    # (not a repository, a safe.directory refusal, ...) when it cannot.
    found = git(path, "rev-parse", "--absolute-git-dir", check=False)
    if found.returncode:
        sys.exit(f"--emit-repo {path}: {found.stderr.strip()}")
    gitdir = found.stdout.strip()
    ref = args.emit_branch
    # Only a full, well-formed branch name, so the ref written is exactly the one given.
    if not ref.startswith("refs/heads/") or git(gitdir, "check-ref-format", ref, check=False).returncode:
        sys.exit(f"--emit-branch {ref}: give a full branch name, such as refs/heads/integration")
    # The snapshot's commits must be storable there: SHA-1 ids cannot go into a SHA-256 repository.
    want = "sha256" if len(snap["base_sha"]) == 64 else "sha1"
    have = git(gitdir, "rev-parse", "--show-object-format").stdout.strip()
    if have != want:
        sys.exit(f"--emit-repo {gitdir} uses {have} object ids, but the snapshot uses {want}")
    # A symbolic ref, even one pointing nowhere, would make git write a different branch.
    if symref(gitdir, ref):
        sys.exit(f"--emit-branch {ref} is a symbolic ref to {symref(gitdir, ref)} in {gitdir}; choose another name")
    # Dry run of the final write: lock the ref, requiring that it does not exist, then let go. This
    # catches an existing ref and a clash with a directory or file of refs (`x` versus `x/y`).
    # NUL-separated (-z): text-mode pipes on Windows turn "\n" into "\r\n", which git would reject.
    probe = git(gitdir, "update-ref", "--stdin", "-z", check=False,
                data=f"start\0verify {ref}\0{'0' * len(snap['base_sha'])}\0prepare\0abort\0")
    if probe.returncode:
        sys.exit(f"--emit-branch {ref} cannot be created in {gitdir}: {probe.stderr.strip()}")
    return gitdir


def symref(gitdir, ref):
    """What `ref` points to if it is a symbolic ref in `gitdir`, else None; writing it would write that."""
    target = git(gitdir, "symbolic-ref", "-q", ref, check=False)
    return None if target.returncode else target.stdout.strip()


def caller_env():
    """The caller's environment without GIT_* variables: their own identity and the current time."""
    return dict({k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, GIT_TERMINAL_PROMPT="0")


def emit_branch(ws, gitdir, ref, tip):
    """Create branch `ref` at `tip` in the repository at `gitdir`; nothing is pushed or overwritten."""
    # Name the tip inside the private workspace, so it can be fetched from there.
    git(ws.repo, "update-ref", "refs/audit/emit", tip)
    # Copy its commits into the receiving repository; no remote, tag or FETCH_HEAD is touched.
    git(gitdir, "fetch", "-q", "--no-tags", "--no-write-fetch-head", str(ws.repo), "refs/audit/emit")
    # The ref may have become a symbolic ref during the build; check again right before writing.
    if symref(gitdir, ref):
        raise RuntimeError(f"{ref} is now a symbolic ref to {symref(gitdir, ref)}")
    write_branch(gitdir, ref, tip)


def write_branch(gitdir, ref, tip):
    """Create `ref` at `tip`, writing that ref itself and never the branch a symbolic ref points to.

    The empty old value makes git refuse if the ref exists, including a symbolic ref to an existing
    branch. --no-deref stops git following a symbolic ref created after the last check; recent git
    (2.56) also refuses a dangling one, while older git (2.50) replaces it with the branch itself.
    The reflog entry carries the operator's own identity and the real time, not the fixed merge
    identity; the commit itself, and so its id, are unchanged.
    """
    git(gitdir, "update-ref", "--no-deref", "-m", "pr-merge-audit build", ref, tip, "", env=caller_env())


def no_network(cfg):
    """Return (argv prefix, network record) for running commands after the snapshot.

    With `"network": "allowed"` commands run as they are. Otherwise they must run without network:
    an environment with no route to any outside address already is; on macOS a sandbox profile and
    on Linux a network namespace make it so. Where neither works, or on another system, the build
    stops here, before anything has run, naming the reason and the setting that allows the network.
    """
    setting = cfg.get("network", "blocked")
    if setting not in ("blocked", "allowed"):
        sys.exit('config: network must be "blocked" (the default) or "allowed"')
    if setting == "allowed":
        return [], {"blocked": False, "how": ""}
    hint = 'set "network": "allowed" in the config to run them with network'
    # Already offline, for example a container started without a network.
    if subprocess.run([sys.executable, "-c", NO_ROUTE_CHECK]).returncode == 0:
        return [], {"blocked": True, "how": "no route to any outside address"}
    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        prefix, how = [shutil.which("sandbox-exec"), "-p", MACOS_NO_NETWORK], "macOS sandbox-exec"
    elif sys.platform.startswith("linux"):
        prefix, how = [sys.executable, "-c", LINUX_NO_NETWORK], "Linux network namespace"
    else:
        sys.exit(f"cannot run setup, test and probe commands without network on {sys.platform}; {hint}")
    # Prove it before any work: the check must find no route from inside.
    check = subprocess.run(prefix + [sys.executable, "-c", NO_ROUTE_CHECK],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if check.returncode != 0:
        reason = check.stdout.strip() or "an outside address is still reachable"
        sys.exit(f"cannot run setup, test and probe commands without network ({how}: {reason}); {hint}")
    return prefix, {"blocked": True, "how": how}


def cmd_build(cfg, args):
    """`build` command: merge-test the snapshot offline and write the results file.

    Phases: pre-flight checks, the sequential merge build, then parallel follow-ups (swap tests,
    culprit searches, probes). Runs PR code; see SECURITY.md.
    """
    check_git()
    # Load the snapshot and validate probes and the branch to emit before doing any work.
    snap = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
    check_probes(cfg, snap)
    emit_to = check_emit(args, snap)
    # The bundle sits next to the snapshot unless given explicitly.
    bundle = args.bundle or str(Path(args.snapshot).with_suffix(".bundle"))
    merge_only = bool(cfg.get("merge_only"))
    if merge_only and args.emit_branch:
        sys.exit("--emit-branch needs a tested build; it cannot be combined with --merge-only")
    print("note: merge-only, no code from any PR is run" if merge_only else
          "note: this runs code from every PR it tries; use a disposable machine without credentials",
          file=sys.stderr)
    # --repeat: build the snapshot once first, in its own work directory and with no branch emitted;
    # this build's report is compared with that one before anything is written or emitted.
    out = Path(args.out or f"results/{snap['date']}.json")
    first = None
    if getattr(args, "repeat", False):
        first_out = out.with_name(out.stem + ".repeat.json")
        cmd_build(cfg, argparse.Namespace(**dict(vars(args), repeat=False, emit_branch=None, emit_repo=None,
                                                 work=str(args.work) + "-repeat", out=str(first_out))))
        first = json.loads(first_out.read_text(encoding="utf-8"))
    # Commands after the snapshot run without network unless the config allows it; stop now if
    # that cannot be arranged. A merge-only build runs no commands.
    network = None
    if not merge_only:
        cfg = dict(cfg)
        cfg["_net_prefix"], network = no_network(cfg)
    # Every deviation from the default rules is recorded and shown at the top of the report.
    overrides = []
    if merge_only:
        dropped = cfg.get("_probes_dropped")
        overrides.append("merge-only run: no tests were run and no code from any PR was executed"
                         + (f"; {dropped} configured probe(s) not run" if dropped else ""))
    # Operator chose to try PRs regardless of their required check.
    if args.ignore_status and cfg.get("required_status"):
        overrides.append(f"required status check `{cfg['required_status']}` ignored")
        cfg = dict(cfg, required_status="")
    # Start the clock and set up the workspace.
    started = time.monotonic()
    ws = Workspace(cfg, snap, bundle, args.work)
    # Pre-flight: stop if test runs would lack submodules or LFS content, unless explicitly allowed.
    # A merge-only build has no test runs, so content they would lack does not matter.
    missing = "" if merge_only else " and ".join(ws.incomplete_checkout(ws.base))
    if missing and not cfg.get("allow_incomplete_checkout"):
        remove_tree(ws.work)
        sys.exit(f"the base {snap['base_sha'][:7]} uses {missing}, which test runs would not contain; "
                 f"set allow_incomplete_checkout to run anyway")
    if missing:
        overrides.append(f"test runs lack {missing} (allow_incomplete_checkout)")
    # Decide which PRs to try, then check their heads for content test runs would lack.
    seq, not_tried = classify(cfg, snap)
    lacking = {} if merge_only else {n: ws.incomplete_checkout(ws.heads[n]) for n in seq}
    lacking = ", ".join(f"#{n} ({' and '.join(m)})" for n, m in lacking.items() if m)
    if lacking and not cfg.get("allow_incomplete_checkout"):
        remove_tree(ws.work)
        sys.exit(f"PRs {lacking} add content test runs would not contain; "
                 f"set allow_incomplete_checkout to run anyway")
    if lacking:
        overrides.append(f"test runs of PRs {lacking} lack that content (allow_incomplete_checkout)")
    print(f"merging {len(seq)} PRs in order", flush=True)
    # Phase 1: sequential build, one test-suite run at a time.
    steps, merged, tip, base_result, final = run_sequence(ws, seq)
    # A failing base makes every later result meaningless: stop and say so.
    sequence_done = time.monotonic()
    if base_result["outcome"] not in ("pass", "flaky"):
        remove_tree(ws.work)
        detail = ", ".join(base_result.get("failures", [])) + (": " + base_result["message"] if base_result.get("message") else "")
        sys.exit(f"tests fail on the base {snap['base_sha'][:7]} before any PR is merged ({detail}); "
                 f"fix the test environment or test_cmd first")
    # Phase 2: follow-up jobs for every held PR, plus probes, on `workers` threads.
    held = [s for s in steps if s["outcome"] != "merged"]
    print(f"{len(merged)} merged, {len(held)} held; running follow-ups", flush=True)
    # Conflicts get a swap test; failures get a culprit search; flaky PRs get neither.
    swaps, culprits, probes = {}, {}, []
    with concurrent.futures.ThreadPoolExecutor(max_workers=cfg["workers"]) as pool:
        jobs = {}
        for s in held:
            n = s["pr"]
            if s["outcome"] == "conflict":
                jobs[pool.submit(swap, ws, n, merged, tip)] = ("swap", n)
            elif s["outcome"] != "flaky":  # it passed on re-run, so there is no failure to trace
                merged_before = [m["pr"] for m in merged if seq.index(m["pr"]) < seq.index(n)]
                jobs[pool.submit(find_culprit, ws, n, merged_before, f"cul-{n}")] = ("culprit", n)
        for probe in cfg["probes"]:
            for target in probe["targets"]:
                jobs[pool.submit(run_probe, ws, probe, target)] = ("probe", (probe["name"], target))
        # Collect results as jobs finish; a job that raised is recorded as an error.
        for fut in concurrent.futures.as_completed(jobs):
            kind, n = jobs[fut]
            try:
                result = fut.result()
            except Exception as exc:  # one broken job must not discard hours of other results
                result = job_error(kind, n, exc)
            if kind == "swap":
                swaps[str(n)] = result
            elif kind == "culprit":
                culprits[str(n)] = result
            else:
                probes.append(result)
    order = {(p["name"], str(t)): i for p in cfg["probes"] for i, t in enumerate(p["targets"])}
    follow_ups_done = time.monotonic()
    # Jobs finish in any order; sort results back into configuration order so output is deterministic.
    probes.sort(key=lambda r: ([p["name"] for p in cfg["probes"]].index(r["probe"]), order[(r["probe"], str(r["target"]))]))
    # The results file: everything the report needs, plus run counts and timings for planning.
    results = {
        "snapshot": {k: snap[k] for k in ("date", "repo", "base_ref", "base_sha")},
        "open_prs": len(snap["prs"]),
        "tools": tool_versions(cfg),
        "test_cmd": " ".join(a.replace("{python}", "python") for a in cfg["test_cmd"]),
        "rules": {
            "required_status": cfg.get("required_status") or "",
            "test_files": cfg["test_files"],
            "order_listed": len(cfg["order"]),
            "overrides": overrides,
        },
        "base_tests": base_result,
        "final_tests": final,
        "merge_only": merge_only,
        "network": network,
        "order": seq,
        "not_tried": not_tried,
        "steps": steps,
        "merged": [m["pr"] for m in merged],
        "swaps": dict(sorted(swaps.items(), key=lambda kv: seq.index(int(kv[0])))),
        "culprits": dict(sorted(culprits.items(), key=lambda kv: seq.index(int(kv[0])))),
        "probes": probes,
        "test_runs": dict(ws.runs, workers=cfg["workers"]),
        "timing": timing_summary({"total": follow_ups_done - started, "sequence": sequence_done - started,
                                  "follow_ups": follow_ups_done - sequence_done}, ws.seconds),
    }
    # With --repeat, compare the two reports; the outcome is recorded, and a difference blocks the branch.
    diff = []
    if first is not None:
        diff = list(difflib.unified_diff(render(cfg, first).splitlines(True), render(cfg, results).splitlines(True),
                                         "first build", "second build"))
        results["reproduced"] = not diff
    # Optionally keep the sequential build's tip as a branch, with a manifest of what it holds.
    # The manifest is a results key the report never reads, so the report is unchanged.
    emit_error = None
    if emit_to and not diff:
        try:
            emit_branch(ws, emit_to, args.emit_branch, tip)
            results["emitted"] = {
                "repo": emit_to, "ref": args.emit_branch, "commit": tip,
                "included": [m["pr"] for m in merged],
                "excluded": [{"pr": s["pr"], "reason": s["outcome"]} for s in held]
                + [{"pr": r["pr"], "reason": "not tried: " + r["reason"]} for r in not_tried],
            }
        except RuntimeError as exc:  # the results are still worth keeping
            emit_error = str(exc)
    # Write the results file and clear the workspace.
    out.parent.mkdir(parents=True, exist_ok=True)
    write_text(out, json.dumps(results, indent=1, sort_keys=True) + "\n")
    remove_tree(ws.work)
    print(f"wrote {out}")
    # A report that did not reproduce fails the build, after both results files are written.
    if diff:
        sys.stdout.writelines(diff)
        held_back = f"; {args.emit_branch} was not created" if emit_to else ""
        sys.exit(f"FAIL: a second build of the same snapshot produced a different report{held_back}")
    if first is not None:
        print("reproduced: a second build of the same snapshot produced the same report")
    # Say where the branch went, or why it was not created.
    if emit_error:
        sys.exit(f"{args.emit_branch} was not created: {emit_error}")
    if emit_to:
        print(f"created {args.emit_branch} at {tip[:7]} in {emit_to}")


# ---------------------------------------------------------------- report


def confirmed(c):
    """Whether a culprit search's candidate also fails (or conflicts) when merged with the PR alone."""
    return bool(c.get("culprit")) and c["pair"]["outcome"] not in ("pass", "flaky")


# C0, DEL and C1 controls (a terminal reads U+009B as CSI and U+009D as OSC), and the bidi
# embedding, override and isolate characters that make text display in another order.
CONTROLS = re.compile("[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]+")


def clean(text, table=False):
    """Text from test output, made safe inside a Markdown code span (and a table cell)."""
    # Collapse control characters, neutralise backticks and cap the length.
    text = CONTROLS.sub(" ", str(text)).replace("`", "'")
    if len(text) > 200:
        text = text[:200] + "..."
    return text.replace("|", "\\|") if table else text


def prose(text):
    """Configuration or snapshot text shown as plain Markdown: one line, punctuation escaped.

    Keeps a name or reason from adding table cells, list items, links, mentions or HTML.
    """
    text = CONTROLS.sub(" ", str(text))
    return re.sub(r"([\\`*_\[\]<>|#!~&@])", r"\\\1", text)


def refs(ns):
    """PR numbers as a comma-separated list of `#N` references."""
    return ", ".join(f"#{n}" for n in ns)


def code(names, table=False):
    """Names as a comma-separated list of Markdown code spans."""
    return ", ".join(f"`{clean(x, table)}`" for x in names)


def render(cfg, res):
    """Render a results file as a GitHub-flavoured Markdown report.

    Pure function of `res`: the same results always produce the same text (see `verify`).
    """
    # Index the results for lookup by PR number.
    snap = res["snapshot"]
    base = f"`{snap['base_ref']}` ({snap['base_sha'][:7]})"
    tools = res["tools"]
    steps = {s["pr"]: s for s in res["steps"]}
    swaps = {int(k): v for k, v in res["swaps"].items()}
    culprits = {int(k): v for k, v in res["culprits"].items()}
    tried = len(res["order"])
    # The report is assembled line by line in `L`; `w` appends one line.
    L = []
    w = L.append
    # Title, then any overrides, so deviations are seen first.
    w(f"**Merge test of the open PRs against {base}**")
    w("")
    rules = res.get("rules", {})
    for o in rules.get("overrides", []):
        w(f"**Override:** {o}.")
        w("")
    # Collapsible section describing exactly how the build was run.
    w("<details>")
    w("<summary><b>Procedure</b></summary>")
    w("")
    # Base, environment and test command, as recorded in the results.
    w(f"- **Base:** `{snap['base_ref']}` at `{snap['base_sha'][:7]}`, with PR heads fetched on {snap['date']}.")
    py = f"Python {tools['python']}, " if tools.get("python") else ""
    w(f"- **Environment:** {py}git {tools['git']}, {tools['os']}.")
    network = res.get("network")
    if network and network.get("blocked"):
        w(f"- **Network:** blocked for every setup, test and probe command ({network['how']}).")
    elif network:
        w("- **Network:** allowed for setup, test and probe commands (`network: allowed` in the config); "
          "their results may depend on what the network returned.")
    if res.get("reproduced"):
        w("- **Reproduced:** a second build of the same snapshot, in its own work directory, produced this "
          "report exactly.")
    elif res.get("reproduced") is False:
        w("- **Not reproduced:** a second build of the same snapshot produced a different report, so this "
          "report depends on more than the snapshot; the first build's results are kept beside this one.")
    skipped = res["final_tests"].get("skipped", 0)
    note = f" {skipped} tests were skipped in the final run." if skipped else ""
    merge_only = res.get("merge_only")
    if merge_only:
        w("- **Test run:** none. This is a merge-only run: a PR counts as merged when `git merge` succeeds.")
    else:
        w(f"- **Test run:** `{res['test_cmd']}` after every merge.{note}")
    # How each phase works, in plain terms.
    w("- **Merging:** each PR is merged with `git merge --no-ff` onto the build so far, in a fixed order "
      "taken from the configuration; PRs not listed there follow in PR-number order.")
    w("  - If a merge conflicts, it's aborted and the PR is recorded as conflicting.")
    # A merge-only run has no test, retry or culprit step, so its Procedure names none.
    if merge_only:
        w("- **Base conflicts:** a conflicting PR that does not merge onto the base by itself is listed as "
          "conflicting with the base and is not compared with the other PRs.")
        w("- **Swap test:** for each other conflicting PR, the merged PR(s) it conflicts with on its own "
          "(`git merge-tree`) are reverted and it is merged in their place.")
    else:
        w("  - If tests fail after a merge, they are run once more; if they fail again the merge is reset "
          "and the PR is recorded as failing. A pass on the second run is recorded as flaky and also reset.")
        w("- **Base conflicts:** a conflicting PR that does not merge onto the base by itself is listed as "
          "conflicting with the base and is not tested further.")
        w("- **Swap test:** for each other conflicting PR, the merged PR(s) it conflicts with on its own "
          "(`git merge-tree`) are reverted, it is merged in their place, and the tests are run again.")
        w("- **Culprit search:** for each PR whose tests fail with no text conflict, or still fail after "
          "its swap, the merge sequence is bisected for a merged PR that makes it fail; that pair "
          "is then merged onto the base alone and tested.")
    # The selection rules in force.
    if rules:
        status = f"`{rules['required_status']}` must pass" if rules["required_status"] else "none required"
        w(f"- **Rules:** status check: {status}; a PR counts as changing tests if a file matches "
          f"`{clean(rules['test_files'])}`; {rules['order_listed']} PRs have a configured position in the "
          f"order. Exclusions, duplicates and features are listed under Not tried.")
    w("")
    w(f"The merge order decides which side of each conflict merged first. A different order would "
      f"give a different set.")
    w("")
    w("</details>")
    w("")
    # Warn if the base itself is unreliable.
    if res["base_tests"]["outcome"] == "flaky":
        failed = res["base_tests"].get("failures")
        w("**Warning:** the tests on the base are flaky (failed, then passed on re-run)"
          + (f": {code(failed)}." if failed else "."))
        w("")
    elif res["base_tests"]["outcome"] != "pass":
        w(f"**Warning:** the tests do not pass on the base itself ({code(res['base_tests'].get('failures', []))}).")
        w("")
    # Headline: how many of the tried PRs combine with all tests passing.
    merged = res["merged"]
    if tried:
        how = "without a text conflict (no tests run)" if merge_only else "with every test passing"
        w(f"### Result: {len(merged)} of {tried} PRs merged together {how}")
        w("")
        w(refs(merged) or "None of them merged.")
    else:
        w("### Result: no PRs were eligible to try")
    w("")

    # Conflicting PRs: first those that conflict with the base itself, then the rest, split by
    # whether their tests pass once swapped in.
    on_base = [n for n in res["order"] if n in swaps and swaps[n].get("outcome") == "base_conflict"]
    ok_swaps = [n for n in res["order"] if n in swaps and swaps[n].get("outcome") == "pass"]
    bad_swaps = [n for n in res["order"] if n in swaps and swaps[n].get("outcome") not in ("pass", "base_conflict")]
    # Section: PRs that do not merge onto the base alone.
    if on_base:
        w(f"### Conflict with `{snap['base_ref']}` ({len(on_base)})")
        w("")
        w(f"These PRs do not merge onto `{snap['base_ref']}` by themselves, so they were not compared with the other PRs. "
          f"Each needs a rebase or a merge of `{snap['base_ref']}` first.")
        w("")
        w(refs(on_base))
        w("")
    # Section: text conflicts that pass once swapped in.
    if ok_swaps:
        title = "Text conflicts between PRs" if merge_only else "Text conflicts; tests pass once swapped in"
        w(f"### {title} ({len(ok_swaps)})")
        w("")
        w("Each pair changes the same lines. One may replace the other, or a rebase may combine them.")
        w("")
        w("| PR | Conflicts with |")
        w("|---|---|")
        for n in ok_swaps:
            w(f"| #{n} | {refs(swaps[n]['blockers']) or '(only the combined build)'} |")
        w("")

    # Section: conflicts whose swap test did not pass (tests fail or are flaky, the swap still
    # conflicts, or it could not run). Culprit pairs found here are collected for the next section.
    pairs = []
    if bad_swaps:
        w(f"### Swap test did not pass ({len(bad_swaps)})")
        w("")
    # One line per PR, worded by what happened to its swap test.
    for n in bad_swaps:
        s = swaps[n]
        out = s.get("outcome")
        if out == "error":
            w(f"- **#{n}:** the swap test could not run ({code([s.get('message', '')])}).")
            continue
        if out in ("conflict", "revert_conflict"):
            what = "still conflicts after the swap" if out == "conflict" else "a blocking PR could not be reverted"
            w(f"- **#{n}:** conflicts with {refs(s['blockers']) or 'the combined build only'}; {what}.")
            continue
        verb = "is flaky on" if out == "flaky" else "fails"
        reverted = f"with {refs(s['blockers'])} reverted" if s["blockers"] else "with nothing to revert"
        w(f"- **#{n}:** {reverted}, {verb} {code(s.get('failures', []))}.")
        c = s.get("culprit", {})
        if c.get("on_base") == "fail":
            w(f"  It also fails on `{snap['base_ref']}` alone.")
        elif c.get("on_base") == "conflict":
            w(f"  It does not merge onto `{snap['base_ref']}` alone.")
        if confirmed(c):
            pairs.append((c["culprit"], n, c["pair"]))
        elif c.get("culprit"):
            w(f"  Bisection pointed at #{c['culprit']}, but that pair passes alone.")
    if bad_swaps:
        w("")

    # Collect culprit pairs from the failures of the sequential build.
    for n in res["order"]:
        c = culprits.get(n)
        if c and confirmed(c):
            pairs.append((c["culprit"], n, c["pair"]))
    # Section: pairs that merge cleanly but fail their tests together.
    if pairs:
        w(f"### No text conflict, but a pair fails its tests ({len(pairs)})")
        w("")
        w(f"Each pair merged onto `{snap['base_ref']}` alone:")
        w("")
        w("| Pair | Result | Failing tests |")
        w("|---|---|---|")
        for a, b, p in pairs:
            w(f"| #{a} + #{b} | {p['outcome']} | {code(p.get('failures', []), table=True)} |")
        w("")

    # Failures without a confirmed culprit, culprit-search errors and flaky PRs.
    other = []
    # One entry per PR whose failure has no confirmed culprit, or that was flaky.
    for n in res["order"]:
        st = steps.get(n, {})
        c = culprits.get(n, {})
        if c.get("error"):
            other.append(f"- **Culprit search could not run:** #{n} ({code([c['error']])}).")
        elif c.get("on_base") == "fail":
            other.append(f"- **Fails its own tests on `{snap['base_ref']}`:** #{n} ({code(st.get('failures', []))}).")
        elif c.get("on_base") == "conflict":
            other.append(f"- **Fails in the build and does not merge onto `{snap['base_ref']}` alone:** #{n} ({code(st.get('failures', []))}).")
        elif c.get("culprit") and not confirmed(c):
            other.append(f"- **Fails only in the full build; bisection pointed at #{c['culprit']}, but that pair passes alone:** #{n} ({code(st.get('failures', []))}).")
        elif c and not c.get("culprit"):
            other.append(f"- **Fails only in the full build, no single culprit found:** #{n} ({code(st.get('failures', []))}).")
        if st.get("outcome") == "flaky":
            failed = f" ({code(st['failures'])})" if st.get("failures") else ""
            other.append(f"- **Flaky (failed, then passed on re-run):** #{n}{failed}.")
    # Section: everything else worth a reader's attention.
    if other:
        w("### Other")
        w("")
        L.extend(other)
        w("")

    # Section: probe results, one row per probe and target.
    if res["probes"]:
        w("### Probes")
        w("")
        w("| Probe | Target | Result | Message |")
        w("|---|---|---|---|")
        for p in res["probes"]:
            t = f"`{snap['base_ref']}`" if p["target"] == "base" else f"#{p['target']}"
            w(f"| {prose(p['probe'])} | {t} | {p['outcome']} | {('`' + clean(p['message'], table=True) + '`') if p['message'] else ''} |")
        w("")

    # PRs not tried, grouped by reason, in a fixed order.
    labels = NOT_TRIED_LABELS
    # Section: PRs not tried, by reason.
    if res["not_tried"]:
        w(f"### Not tried ({len(res['not_tried'])} of {res['open_prs']} open PRs)")
        w("")
    for key, label in labels:
        rows = [r for r in res["not_tried"] if r["reason"] == key]
        if not rows:
            continue
        if key in ("excluded", "duplicate"):
            w(f"- **{label}:**")
            for r in rows:
                w(f"  - #{r['pr']}: {prose(r['detail'])}")
        elif key == "status":
            w(f"- **{label}:** " + ", ".join(f"#{r['pr']} ({prose(r['detail'])})" for r in rows))
        else:
            w(f"- **{label}:** {refs(r['pr'] for r in rows)}")
    if res["not_tried"]:
        w("")
    # Cost summary, so readers can estimate the effort of a re-run.
    runs = res.get("test_runs")
    # Footer: how many test-suite runs the build took. A merge-only build took none.
    if merge_only:
        runs = tried = None
    if runs:
        total = runs["sequence"] + runs["swap"] + runs["culprit"] + runs["probe"]
        w(f"**Test-suite runs:** {total} in total: {runs['sequence']} for the sequential build, "
          f"{runs['swap']} for swap tests, {runs['culprit']} for culprit searches and {runs['probe']} "
          f"for probes. The sequential build runs one at a time; the rest ran on {runs['workers']} "
          f"parallel workers. Running time scales with the time one test-suite run takes on the "
          f"machine used.")
        w("")
    # Serial-landing comparison, in counts only, so the report stays deterministic. N is the number
    # of PRs tried: landing them one at a time, every PR still open is re-tested after each landing,
    # so the runs are N + (N - 1) + ... + 1 = N(N+1)/2. `estimate` turns this into hours.
    if tried:
        serial = tried * (tried + 1) // 2
        # Compare with this build's counted runs; a ratio only when serial landing costs more.
        vs = f", against the {total} this build counted" if runs else ""
        if runs and serial > total:
            vs += f" ({serial / total:.1f} times as many)"
        w(f"**Serial landing (estimate):** landing the N = {tried} PRs tried here one at a time, re-testing "
          f"every PR still open after each landing, would take N(N+1)/2 = {serial} full test-suite runs{vs}. "
          f"The `estimate` command converts these counts to hours using a build's measured run times.")
        w("")
    # Closing caveat on what the results prove.
    if merge_only:
        w("A merge without a text conflict only shows that the changes do not overlap. "
          "It doesn't show the PRs work together; that takes a build with tests.")
    else:
        w("Tests passing only shows that the PRs combine. It doesn't show each fix is correct.")
    return "\n".join(L) + "\n"


# Why a PR was not tried, in the report's order and words.
NOT_TRIED_LABELS = [
    ("excluded", "Excluded"),
    ("status", "Required status check not successful"),
    ("draft", "Draft"),
    ("duplicate", "Same change as another open PR"),
    ("feature", "Feature, left for separate review"),
    ("no_tests", "Changes code without tests"),
]


def check_results(res):
    """Raise ValueError unless `res` holds the build records every build writes, so a snapshot,
    an empty object or a cut-off file is never read as a build that found nothing."""
    if not isinstance(res, dict):
        raise ValueError("not a results object")
    for key in ("order", "steps", "not_tried"):
        if not isinstance(res.get(key), list):
            raise ValueError("not a build's results: %r is missing or not a list" % key)


def findings(res):
    """The report's findings as flat records: one per PR, in build order then not tried, then
    one per probe. Each value comes from the results file as it is."""
    steps = {s["pr"]: s for s in res.get("steps", [])}
    swaps, culprits = res.get("swaps", {}), res.get("culprits", {})
    merged = set(res.get("merged", []))
    rows = []
    for n in res.get("order", []):
        st, sw, c = steps.get(n, {}), swaps.get(str(n), {}), culprits.get(str(n), {})
        # The PRs this one conflicts with, or the confirmed culprit its tests fail with.
        if st.get("outcome") == "conflict":
            others = sw.get("blockers", [])
        else:
            others = [c["culprit"]] if confirmed(c) else []
        rows.append({"kind": "pr", "pr": n, "result": st.get("outcome", ""), "merged": n in merged,
                     "with": others, "files": st.get("files", []),
                     "failures": st.get("failures", []), "swap": sw.get("outcome", ""),
                     "on_base": c.get("on_base", ""), "detail": st.get("message", ""),
                     "reason": ""})
    for t in res.get("not_tried", []):
        rows.append({"kind": "pr", "pr": t["pr"], "result": "not_tried", "merged": False,
                     "with": [], "files": [], "failures": [], "swap": "", "on_base": "",
                     "detail": t.get("detail", ""), "reason": t.get("reason", "")})
    for p in res.get("probes", []):
        rows.append({"kind": "probe", "probe": p["probe"], "target": p["target"],
                     "result": p["outcome"], "detail": p.get("message", "")})
    return rows


# --audit-json: the same records as --json, each as a finding of format audit-result/1.
AUDIT_FORMAT = "audit-result/1"


def _numbers(prs):
    """`#1`, `#1 and #2`, `#1, #2 and #3`."""
    names = ["#%s" % n for n in prs]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def audit_finding(row, res):
    """One --json record as an audit finding: a rule and severity fixed by the record's kind
    and result, one sentence, and the base the build ran on as evidence."""
    result = row["result"]
    slug = "".join(ch if ch.isalnum() else "-" for ch in result.lower()).strip("-") or "unknown"
    if row["kind"] == "probe":
        where = "the base" if row["target"] == "base" else "PR #%s" % row["target"]
        verb = {"pass": "passes", "fail": "fails"}.get(result, "gives " + result)
        text = "Probe '%s' %s on %s" % (row["probe"], verb, where)
        if row.get("detail"):
            text += ": " + " ".join(str(row["detail"]).split())
        severity = "info" if result == "pass" else "high"
    else:
        pr = "PR #%s" % row["pr"]
        if result == "merged":
            text = pr + (" merges" if res.get("merge_only") else " merges and the tests pass")
            severity = "info"
        elif result == "not_tried":
            label = dict(NOT_TRIED_LABELS).get(row["reason"], row["reason"] or "no reason given")
            text = "%s was not tried: %s" % (pr, label[0].lower() + label[1:])
            if row.get("detail"):
                text += " (%s)" % " ".join(str(row["detail"]).split())
            severity = "info"
        elif result == "conflict":
            text = "%s conflicts" % pr
            text += " with %s" % _numbers(row["with"]) if row["with"] else " with the PRs before it"
            text += " in %s" % ", ".join(row["files"]) if row["files"] else ""
            if row["swap"] == "base_conflict":
                text += "; it does not merge onto the base alone either"
            elif row["swap"]:
                instead = " in place of " + _numbers(row["with"]) if row["with"] else " instead"
                if row["swap"] == "pass" and res.get("merge_only"):
                    # A merge-only build runs no tests: a pass there only means it merged.
                    text += ";%s it merges cleanly" % instead
                elif row["swap"] == "pass":
                    text += "; merged%s, the tests pass" % instead
                else:
                    text += "; merged%s, the tests give: %s" % (instead, row["swap"])
            severity = "medium"
        else:
            # Any test outcome that held the PR back (fail, error, flaky, ...).
            text = "%s %s" % (pr, {"fail": "fails", "flaky": "is flaky in"}.get(
                result, "gives %s in" % result))
            text += " " + ", ".join(row["failures"]) if row["failures"] else " its tests"
            if row["with"]:
                text += " when merged with %s" % _numbers(row["with"])
            if row["on_base"] == "fail":
                text += ", and also on the base alone"
            elif row["on_base"] == "pass":
                text += ", but passes on the base alone"
            if row.get("detail"):
                text += ": " + " ".join(str(row["detail"]).split())
            severity = "medium" if result == "flaky" else "high"
    snap = res.get("snapshot", {})
    evidence = {}
    if snap.get("base_ref"):
        evidence["ref"] = snap["base_ref"]
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", str(snap.get("base_sha", ""))):
        evidence["commit"] = snap["base_sha"]
    if row["kind"] == "pr" and len(row["files"]) == 1:
        evidence["path"] = row["files"][0]
    return {"rule": "pr-merge-audit.%s.%s" % (row["kind"], slug), "severity": severity,
            "message": text, "evidence": evidence or {"ref": "results"}, "record": row}


def audit_result(res, errors=()):
    """The audit result object for a results file (or, with ERRORS, for one that failed)."""
    found = [audit_finding(r, res) for r in findings(res)] if not errors else []
    snap = res.get("snapshot", {})
    target = {"kind": "repository", "name": str(snap.get("repo") or "-")}
    if snap.get("base_ref"):
        target["base"] = str(snap["base_ref"])
    code = 2 if errors else (1 if any(f["severity"] != "info" for f in found) else 0)
    return {"format": AUDIT_FORMAT, "tool": {"name": "pr-merge-audit", "version": __version__},
            "target": target, "exit": code, "findings": found,
            "errors": [{"message": m} for m in errors]}


def cmd_report(cfg, args):
    """`report` command: render a results file to Markdown, or to JSON with `--json`
    (stdout or `--out`)."""
    if args.audit_json:
        return report_audit(args)
    res = json.loads(Path(args.results).read_text(encoding="utf-8"))
    # A snapshot, an empty object or a cut-off file holds no build to report.
    try:
        check_results(res)
    except ValueError as exc:
        sys.exit(f"{args.results}: {exc}")
    # Render, then write to a file or standard output.
    if args.json:
        text = json.dumps(findings(res), indent=2, sort_keys=True) + "\n"
    else:
        text = render(cfg, res)
    if args.out:
        write_text(Path(args.out), text)
    else:
        sys.stdout.write(text)


def report_audit(args):
    """`report --audit-json`: one audit result object; exit 1 if a finding is above info, 2 if
    the results file cannot be read. The object is written in every case."""
    errors, res = [], {}
    try:
        res = json.loads(Path(args.results).read_text(encoding="utf-8"))
        check_results(res)
        doc = audit_result(res)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        errors.append("cannot read results file %s: %s" % (args.results, exc))
        sys.stderr.write("pr-merge-audit: %s\n" % errors[0])
        doc = audit_result({}, errors)
    text = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    if args.out:
        write_text(Path(args.out), text)
    else:
        sys.stdout.write(text)
    sys.exit(doc["exit"])


def cmd_verify(cfg, args):
    """`verify` command: check that rendering is stable and, optionally, matches a golden report."""
    res = json.loads(Path(args.results).read_text(encoding="utf-8"))
    # Render twice from independent reads; any difference means non-deterministic output.
    a, b = render(cfg, res), render(cfg, json.loads(Path(args.results).read_text(encoding="utf-8")))
    if a != b:
        sys.exit("FAIL: two renders of the same results differ")
    # Optionally compare with a reviewed report and show a diff on mismatch.
    if args.golden:
        want = Path(args.golden).read_text(encoding="utf-8")
        if a != want:
            sys.stdout.writelines(difflib.unified_diff(want.splitlines(True), a.splitlines(True), "golden", "rendered"))
            sys.exit("FAIL: report differs from the golden copy")
    print("PASS: report is stable" + (" and matches the golden copy" if args.golden else ""))


def cmd_estimate(cfg, args):
    """Time one test-suite run here and scale it by the run counts of a reference build."""
    snap = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
    ref = json.loads(Path(args.reference).read_text(encoding="utf-8"))
    # The reference build must carry per-phase run counts.
    runs = ref.get("test_runs")
    if not runs:
        sys.exit(f"{args.reference} has no test_runs counts; use results from a newer build")
    check_git()
    bundle = args.bundle or str(Path(args.snapshot).with_suffix(".bundle"))
    # The timed run is a setup and test run like a build's: without network unless allowed.
    cfg = dict(cfg)
    cfg["_net_prefix"], _ = no_network(cfg)
    # Time one real test-suite run on the base, on this machine.
    ws = Workspace(cfg, snap, bundle, args.work)
    wt = ws.tree("estimate", ws.base)
    argv = fill(cfg["test_cmd"], python=cfg["python"])
    start = time.monotonic()
    ws.test_once(wt, argv)
    one = time.monotonic() - start
    ws.drop(wt)
    remove_tree(ws.work)
    # Scale the reference build's run counts by the number of PRs this snapshot would try.
    tried = len(classify(cfg, snap)[0])
    scale = tried / max(1, len(ref["order"]))
    # Sequential runs happen one at a time; follow-up runs share the workers.
    seq = runs["sequence"] * scale * one
    rest = (runs["swap"] + runs["culprit"] + runs["probe"]) * scale * one / max(1, cfg["workers"])
    print(f"one test-suite run here: {one:.0f} s")
    print(f"scaled from the reference build ({len(ref['order'])} PRs tried; {scale:.2f}x for this snapshot):")
    print(f"  sequential build  ~{seq / 60:.0f} min")
    print(f"  follow-up jobs    ~{rest / 60:.0f} min on {cfg['workers']} workers")
    print(f"  total             ~{(seq + rest) / 60:.0f} min (merges and bisection rebuilds add some more)")
    # Landing this snapshot's PRs one at a time instead, at the suite time just measured here.
    for line in serial_landing(tried, one):
        print(line)


def serial_landing(n, one):
    """Lines estimating the cost of landing `n` PRs one at a time, at `one` seconds per suite run.

    Machine-dependent, so it is printed by `estimate` and never put in the report.
    """
    # Every PR still open is re-tested after each landing: n + (n - 1) + ... + 1 runs.
    serial = n * (n + 1) // 2
    return [f"serial landing of the N = {n} PRs this snapshot would try, one at a time (estimate):",
            f"  N(N+1)/2 = {serial} full runs x {one:.1f} s  ~{serial * one / 3600:.1f} machine-hours",
            f"  N x {one:.1f} s                 ~{n * one / 3600:.1f} hours to land them, assuming one suite run "
            f"at a time (each landing waits for its run)"]


class _Parser(argparse.ArgumentParser):
    """With `report --audit-json`, a usage error is still written as one audit result object."""

    def error(self, message):
        """Report a usage error: as the object with --audit-json, else as argparse does."""
        argv = sys.argv[1:]
        if "--audit-json" in (argv[:argv.index("--")] if "--" in argv else argv):
            self.print_usage(sys.stderr)
            sys.stderr.write("%s: error: %s\n" % (self.prog, message))
            doc = audit_result({}, [message])
            sys.stdout.write(json.dumps(doc, indent=2, sort_keys=True) + "\n")
            sys.exit(2)
        argparse.ArgumentParser.error(self, message)


def main():
    """Command-line entry point: parse arguments and dispatch to the sub-command."""
    for stream in (sys.stdout, sys.stderr):  # a PR title the console's code page lacks must not crash
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    # Command-line interface: a global --config and one sub-command per phase.
    ap = _Parser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default="config.json")
    sub = ap.add_subparsers(dest="cmd", required=True)
    # snapshot: freeze PR metadata and commits (network).
    s = sub.add_parser("snapshot")
    s.add_argument("--date")
    s.add_argument("--out", default="snapshots")
    s.add_argument("--work", default="work")
    # build: run the merge test on a snapshot (offline; runs PR code).
    b = sub.add_parser("build")
    b.add_argument("--snapshot", required=True)
    b.add_argument("--bundle")
    b.add_argument("--work", default="work/build")
    b.add_argument("--out")
    b.add_argument("--ignore-status", action="store_true",
                   help="try PRs whatever their required status check says (shown in the report)")
    b.add_argument("--merge-only", action="store_true",
                   help="only merge: run no tests, setup or probes, so no code from any PR is executed; "
                        "tries every PR and needs no test_cmd")
    b.add_argument("--emit-branch", metavar="REF",
                   help="create branch REF (e.g. refs/heads/integration) at the merged, passing build; never overwrites")
    b.add_argument("--emit-repo", metavar="PATH", help="local git repository that receives --emit-branch; nothing is pushed")
    b.add_argument("--repeat", action="store_true",
                   help="build the snapshot twice and fail if the two reports differ; the first build's "
                        "results are kept next to --out as NAME.repeat.json")
    # report: render a results file as Markdown.
    r = sub.add_parser("report")
    r.add_argument("--results", required=True)
    r.add_argument("--out")
    form = r.add_mutually_exclusive_group()
    form.add_argument("--json", action="store_true")
    form.add_argument("--audit-json", action="store_true",
                      help="one audit result object (format audit-result/1); exit 1 if a PR or "
                           "probe failed or conflicted, 2 if the results file cannot be read")
    # verify: check the report is stable and matches a golden copy.
    v = sub.add_parser("verify")
    v.add_argument("--results", required=True)
    v.add_argument("--golden")
    # estimate: predict the running time of a build on this machine.
    e = sub.add_parser("estimate")
    e.add_argument("--snapshot", required=True)
    e.add_argument("--bundle")
    e.add_argument("--reference", required=True, help="results file of an earlier build")
    e.add_argument("--work", default="work/estimate")
    # Parse, load the configuration where needed, and dispatch.
    args = ap.parse_args()
    # report and verify read only a results file, so they need no project config.
    merge_only = getattr(args, "merge_only", False)
    cfg = (load_config(args.config, merge_only, runs_tests=args.cmd != "snapshot")
           if args.cmd in ("snapshot", "build", "estimate") else {})
    {"snapshot": cmd_snapshot, "build": cmd_build, "report": cmd_report, "verify": cmd_verify, "estimate": cmd_estimate}[args.cmd](cfg, args)


# Run as a script.
if __name__ == "__main__":
    main()
