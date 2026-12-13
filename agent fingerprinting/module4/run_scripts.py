#!/usr/bin/env python3
"""
Script runner: runs drafted scripts as the script actor, one session per script.

Each session: a fresh role session (assume.py, random UUID name); credentials only through environment
variables; the AWS config and credentials files hidden; region us-west-2 set explicitly; one script; a time
limit (default 300 s); one session at a time. Every script is started through calltrace_run.py, which records
each AWS call locally (OPEN-43; measurement only, never a feature).

Rules enforced:
  --label probe   draft-2 scripts only (C5: draft-1 scripts run exactly once, in collection)
  --label study   draft-1 scripts only, and each at most once, ever (checked against every earlier run)
  a missing script is never "run" (Module 3 run-1 lesson); a second runner cannot start while one runs

  python run_scripts.py --spec idp_account_spec_v0.3.yaml --label probe \\
      --pick anthropic/claude-haiku-5-5/T01/draft2 --pick gemini/gemini-3.5-flash-lite/T08/draft2
(--pick the same script twice to run it twice; picks are relative to --drafts, default ~/idp/drafts_out)

Writes a private run folder ~/idp/runs/<label>_<stamp>/ :
  sessions.csv (one row per session, written as each one finishes), NN_<session>.out / .err (stdout, stderr),
  NN_<session>.calls.jsonl (local call record)
Exit codes: 0 all sessions ran (a script's own failure is data, not a runner failure), 1 stopped before running.
"""
import argparse
import csv
import datetime
import glob
import hashlib
import os
import platform
import subprocess
import sys
import tempfile
import time

import boto3
import botocore
import yaml

import assume

FIELDS = ["run_id", "idx", "session_name", "label", "provider", "model", "task", "draft", "script_sha256",
          "started_utc", "ended_utc", "duration_ms", "exit_code", "status", "stdout_file", "stderr_file",
          "calls_file", "region", "python", "boto3", "botocore"]
LABEL_DRAFT = {"probe": "draft2", "study": "draft1"}
TRACE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calltrace_run.py")
GAP_SECONDS = 2


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def iso(t):
    return t.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sha256(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def parse_pick(pick):
    parts = pick.strip("/").split("/")
    if len(parts) != 4 or not parts[2].startswith("T") or not parts[3].startswith("draft"):
        raise ValueError(f"pick must look like provider/model/Txx/draftN, got {pick!r}")
    return {"provider": parts[0], "model": parts[1], "task": parts[2], "draft": parts[3]}


def earlier_study_picks(runs_root):
    done = set()
    for path in glob.glob(os.path.join(runs_root, "*", "sessions.csv")):
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                if row.get("label") == "study":
                    done.add("/".join(row[k] for k in ("provider", "model", "task", "draft")))
    return done


class Runner:
    def __init__(self, spec, label, picks, drafts_root, runs_root, profile="runner", timeout=300,
                 assume_fn=None, sleep=time.sleep, log=print):
        self.s, self.label, self.picks = spec, label, picks
        self.drafts_root, self.runs_root = drafts_root, runs_root
        self.timeout, self.sleep, self.log = timeout, sleep, log
        self.region = spec["region"]
        self.assume_fn = assume_fn or (lambda: assume.assume(spec, profile))

    def preflight(self):
        problems, items = [], []
        if self.label not in LABEL_DRAFT:
            return [f"label must be one of {sorted(LABEL_DRAFT)}"], []
        done = earlier_study_picks(self.runs_root) if self.label == "study" else set()
        seen = set()
        for p in self.picks:
            try:
                meta = parse_pick(p)
            except ValueError as e:
                problems.append(str(e))
                continue
            key = "/".join(meta[k] for k in ("provider", "model", "task", "draft"))
            if meta["draft"] != LABEL_DRAFT[self.label]:
                problems.append(f"{key}: label {self.label} runs {LABEL_DRAFT[self.label]} scripts only")
            if self.label == "study" and (key in done or key in seen):
                problems.append(f"{key}: already run as study data; a study script runs exactly once")
            seen.add(key)
            path = os.path.join(self.drafts_root, key, "script.py")
            if not os.path.isfile(path):
                problems.append(f"{key}: script.py missing ({path}); nothing run")
            items.append((meta, path))
        return problems, items

    def run(self):
        problems, items = self.preflight()
        for p in problems:
            self.log(f"STOP: {p}")
        if problems:
            return 1
        os.makedirs(self.runs_root, exist_ok=True)
        lock = os.path.join(self.runs_root, ".runner.lock")
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            self.log(f"STOP: another runner seems active ({lock}); if not, delete that file")
            return 1
        os.close(fd)
        try:
            return self._run(items)
        finally:
            os.remove(lock)

    def _run(self, items):
        run_id = f"{self.label}_{now().strftime('%Y%m%dT%H%M%SZ')}"
        folder = os.path.join(self.runs_root, run_id)
        os.makedirs(folder)
        csv_path = os.path.join(folder, "sessions.csv")
        with open(csv_path, "w", newline="", encoding="utf-8") as fh:
            csv.DictWriter(fh, FIELDS).writeheader()
        versions = {"python": platform.python_version(), "boto3": boto3.__version__, "botocore": botocore.__version__}
        days = set()
        self.log(f"run {run_id}: {len(items)} session(s), time limit {self.timeout}s each")
        for idx, (meta, path) in enumerate(items, 1):
            creds, name, _acct = self.assume_fn()
            env = assume.child_env(creds, self.region)
            base = f"{idx:02d}_{name[:8]}"
            out_f, err_f = os.path.join(folder, base + ".out"), os.path.join(folder, base + ".err")
            calls_f = os.path.join(folder, base + ".calls.jsonl")
            env["IDP_CALL_LOG"] = calls_f   # OPEN-43: local call record (measurement only)
            digest = sha256(path)
            t0 = now()
            with open(out_f, "wb") as out, open(err_f, "wb") as err, tempfile.TemporaryDirectory() as cwd:
                try:
                    rc = subprocess.run([sys.executable, TRACE, path], env=env, cwd=cwd, stdout=out, stderr=err,
                                        timeout=self.timeout).returncode
                    status = "ok" if rc == 0 else "error"
                except subprocess.TimeoutExpired:
                    rc, status = "", "timeout"
            t1 = now()
            days.update({t0.strftime("%Y/%m/%d"), t1.strftime("%Y/%m/%d")})
            row = dict(run_id=run_id, idx=idx, session_name=name, label=self.label, script_sha256=digest,
                       started_utc=iso(t0), ended_utc=iso(t1), duration_ms=int((t1 - t0).total_seconds() * 1000),
                       exit_code=rc, status=status, stdout_file=os.path.basename(out_f),
                       stderr_file=os.path.basename(err_f),
                       calls_file=os.path.basename(calls_f), region=self.region, **meta, **versions)
            with open(csv_path, "a", newline="", encoding="utf-8") as fh:
                csv.DictWriter(fh, FIELDS).writerow(row)
            self.log(f"  {idx:02d} {name[:8]} {meta['provider']}/{meta['task']}/{meta['draft']}: {status} "
                     f"(exit {rc}, {row['duration_ms']} ms)")
            if idx < len(items):
                self.sleep(GAP_SECONDS)
        self.log(f"saved {folder} (private)")
        self.log("CloudTrail delivers in about 5 to 15 minutes. Then sync only these days (WSL bash):")
        inc = " ".join(f'--include "*/{d}/*"' for d in sorted(days))
        self.log('ACCT=$(aws sts get-caller-identity --query Account --output text) && aws s3 sync '
                 f's3://idp-trail-logs-$ACCT/AWSLogs/$ACCT/CloudTrail/ ~/idp/trail_logs/ --exclude "*" {inc}')
        return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", required=True)
    ap.add_argument("--label", required=True, choices=sorted(LABEL_DRAFT))
    ap.add_argument("--pick", action="append", required=True, help="provider/model/Txx/draftN (repeatable)")
    ap.add_argument("--drafts", default=os.path.expanduser("~/idp/drafts_out"))
    ap.add_argument("--runs", default=os.path.expanduser("~/idp/runs"))
    ap.add_argument("--runner-profile", default="runner")
    ap.add_argument("--timeout", type=int, default=300)
    a = ap.parse_args()
    with open(a.spec, encoding="utf-8") as fh:
        spec = yaml.safe_load(fh)
    sys.exit(Runner(spec, a.label, a.pick, a.drafts, a.runs, a.runner_profile, a.timeout).run())


if __name__ == "__main__":
    main()
