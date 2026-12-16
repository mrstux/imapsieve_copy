#!/bin/bash
# Modified by Stuart Espey for Mailcow usage
# Original Author: Zhang Huangbin <zhb@iredmail.org>
# Keep the existing single-file bind mount and Ofelia command.
set -eu
umask 077
exec 9<"$0"
flock -xn 9

# Mailcow's rspamd-pipe-* scripts exit zero even when a request fails.
# Keep their order and flags, checking each controller response separately.
exec /usr/bin/python3 -I - "$@" <<'PY'
import argparse
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import syslog
from uuid import uuid4

SPOOL = Path("/var/vmail/imapsieve_copy")
SOCKET = "/var/lib/rspamd/rspamd.sock"
FLAGS = {"spam": (13, 11), "ham": (11, 13)}


def report(message):
    print(message, flush=True)
    syslog.syslog(syslog.LOG_MAIL | syslog.LOG_INFO, "scan_reported_mails: " + message)


def request(path, endpoint, flag, kind):
    # Limit both time and response size. Never log the body or message ID.
    cmd = [
        "/usr/bin/curl", "-q", "-s", "--max-time", "30", "--max-filesize", "1048576",
        "--noproxy", "*", "--unix-socket", SOCKET, "--data-binary", "@-",
        "--write-out", "\n%{http_code}",
    ]
    if flag:
        cmd += ["-H", f"Flag: {flag}"]
    cmd.append(f"http://rspamd.{os.environ['COMPOSE_PROJECT_NAME']}_mailcow-network/{endpoint}")
    with path.open("rb") as message:
        # Hold the same lock through an in-flight request if the worker dies.
        result = subprocess.run(cmd, stdin=message, stdout=subprocess.PIPE, pass_fds=(9,))
    body, _, status = result.stdout.rpartition(b"\n")
    if result.returncode:
        raise ValueError(f"{endpoint} curl={result.returncode}")

    # Exact Rspamd 4.2.3 replies. Reject mixed, empty and ambiguous results.
    if flag:
        if status == b"200" and re.fullmatch(
            rb'\{"success":true,"hashes":\["[0-9a-f]{128}"(?:,"[0-9a-f]{128}")*\]\}', body
        ):
            return "accepted"
    elif status == b"200" and body == b'{"success":true}':
        return "accepted"
    elif status == b"208" and re.fullmatch(
        rb'\{"error":"<[^"\\\x00-\x1f]*> has been already learned as ' + kind.encode() + rb', ignore it"\}', body
    ):
        return "duplicate"
    raise ValueError(f"{endpoint} unconfirmed HTTP {status.decode('ascii')}")


def move(path, directory):
    # One worker, same filesystem. Never overwrite a previous attempt with
    # the same basename. The directory records the next outstanding step.
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / (uuid4().hex + ".eml")
    if os.path.lexists(target):
        raise FileExistsError("checkpoint collision")
    return path.rename(target)


def process(path, kind, stage):
    delete, add = FLAGS[kind]
    work = SPOOL / "processing" / kind
    if path.stat().st_size == 0:
        raise ValueError("empty sample")
    if stage == "incoming":
        path = move(path, work)
        stage = "fuzzydel"
    if stage == "fuzzydel":
        request(path, "fuzzydel", delete, kind)
        path = move(path, work / "bayes")
        stage = "bayes"
    if stage == "bayes":
        stage = "fuzzyadd-" + request(path, "learn" + kind, None, kind)
        path = move(path, work / stage)
    request(path, "fuzzyadd", add, kind)
    path.unlink()
    return stage


def pending():
    # Visit later stages first so each sample gets at most one attempt per run.
    for stage in ("fuzzyadd-duplicate", "fuzzyadd-accepted", "bayes", "fuzzydel", "incoming"):
        for kind in FLAGS:
            work = SPOOL / "processing" / kind
            directory = {"incoming": SPOOL / kind, "fuzzydel": work}.get(stage, work / stage)
            if directory.exists():
                for path in sorted(directory.iterdir()):
                    if path.suffix == ".eml" and not path.is_symlink() and path.is_file():
                        yield path, kind, stage


parser = argparse.ArgumentParser(prog="scan_reported_mails.sh")
parser.add_argument("--limit", type=int, help="maximum samples attempted across both classes")
args = parser.parse_args()
if args.limit is not None and args.limit < 1:
    parser.error("--limit must be positive")
if not os.environ.get("COMPOSE_PROJECT_NAME"):
    sys.exit("COMPOSE_PROJECT_NAME is required")
if os.geteuid() == 0:
    user = pwd.getpwnam("vmail")
    os.setgroups([])
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)

counts = {"spam": 0, "ham": 0, "duplicate": 0, "failed": 0}
for path, kind, stage in pending():
    try:
        result = process(path, kind, stage)
        counts["duplicate" if result == "fuzzyadd-duplicate" else kind] += 1
    except (OSError, ValueError) as error:
        reason = f"errno={error.errno}" if isinstance(error, OSError) else str(error)
        report(f"{kind} retained: {reason}")
        counts["failed"] += 1
    if sum(counts.values()) == args.limit:
        break

if sum(counts.values()):
    report("accepted spam={spam} ham={ham} already-learned={duplicate} retained={failed}".format(**counts))
sys.exit(int(counts["failed"] > 0))
PY
