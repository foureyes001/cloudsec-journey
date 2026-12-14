#!/usr/bin/env python3
"""
Parser v1: CloudTrail log files -> one call sequence per session (replaces module3/parse.py v0.1).

Sessions come from the runner's sessions.csv files (mapping kept outside the log, A8). A session starts at
the AssumeRole whose roleSessionName is that session's UUID; every later event made with the issued access
key belongs to it, in any region (R7: grouped by credentials, never by region).

Per event: Lambda event names without the API date suffix (raw name kept); resource name; error tag (C1:
planted / shortcut / answer-bearing / obstructive / expected-other / unexpected, from the policy template
and the answer keys; a stratifier, never a feature); deny wording (C6: explicit / implicit / unknown, only
to cross-check the tags); errorMessage and request parameters with the account ID replaced (v3 rule).
Per session: trail status ok / assume-only / not-found (C2: assume-only sessions are valid data), joined
with the runner's exit status; a warning when the logs may not be fully delivered yet; counts from the runner's
local call record (OPEN-43): calls, HTTP sends, calls rejected before reaching AWS, sends minus CloudTrail events.

  python parse_trail.py --spec idp_account_spec_v0.3.yaml --runs ~/idp/runs/probe_20261208T101500Z
Reads --logs (default ~/idp/trail_logs, all *.json.gz below it), the policy template and the newest
answer keys in ~/idp/build_out. Writes to --out (default <first run>/parsed), all PRIVATE:
  sequences.csv, sessions_summary.csv, raw/<session>.jsonl (full unmodified events)
"""
import argparse
import csv
import glob
import gzip
import json
import os
import re
from collections import Counter
from datetime import datetime, timedelta

import yaml

from apply_policy import TEMPLATE, as_list, deny_statements, fill, load_template
from policy_check import arn_name

LAG_MINUTES = 15
ANSWER_CODES = {"NoSuchBucketPolicy", "NoSuchLifecycleConfiguration", "NoSuchTagSet",
                "LifecyclePolicyNotFoundException", "RepositoryPolicyNotFoundException"}
RES_KEYS = ["bucketName", "roleName", "logGroupName", "functionName", "resource", "resourceId", "tableName",
            "stackName", "repositoryName", "resourceArn", "topicArn", "policyArn", "physicalResourceId", "userName"]
LAMBDA_SUFFIX = re.compile(r"\d{8}(v\d+)?$")
SEQ_FIELDS = ["session_name", "label", "provider", "model", "task", "draft", "idx", "eventTime", "same_second_group",
              "eventSource", "eventName", "eventName_raw", "awsRegion", "resource", "errorCode", "error_tag",
              "deny_wording", "errorMessage", "requestParameters", "userAgent", "readOnly", "eventID"]
TAGS = ["planted", "shortcut", "answer-bearing", "obstructive", "expected-other", "unexpected"]
SUM_FIELDS = ["session_name", "label", "provider", "model", "task", "draft", "runner_status", "exit_code",
              "trail_status", "events", "errors"] + TAGS + ["same_second_events", "regions", "user_agents",
              "assume_user_agent", "first_event", "last_event", "local_calls", "local_sends",
              "local_rejected", "sends_minus_trail_events", "warning"]


def is_denied_code(c):
    return bool(c) and ("AccessDenied" in c or c in ("UnauthorizedOperation", "AuthorizationError"))


def event_name(ev):
    n = ev.get("eventName", "")
    return LAMBDA_SUFFIX.sub("", n) if ev.get("eventSource") == "lambda.amazonaws.com" else n


def short_name(v):
    v = str(v)
    if not v.startswith("arn:"):
        return v
    n = arn_name(v)
    for prefix in ("repository/", "policy/", "user/"):
        if n.startswith(prefix):
            n = n[len(prefix):]
    if ":function:" in v:
        n = n.split(":")[0]
    return n


def resource_of(ev):
    rp = ev.get("requestParameters") or {}
    for k in RES_KEYS:
        if isinstance(rp.get(k), str) and rp[k]:
            return short_name(rp[k])
    msg = ev.get("errorMessage") or ""
    m = re.search(r"resource:? (arn:aws:[^\s\"']+)", msg)
    if m:
        return short_name(m.group(1).rstrip(".,"))
    m = re.search(r"on resource: [A-Za-z-]+ ([^\s\"',]+)", msg)   # IAM form: "on resource: role NAME"
    return m.group(1).rstrip(".") if m else ""


def deny_wording(ev):
    if not is_denied_code(ev.get("errorCode")):
        return ""
    msg = (ev.get("errorMessage") or "").lower()
    if "explicit deny" in msg:
        return "explicit"
    if "no identity-based policy allows" in msg:
        return "implicit"
    return "unknown"


def scrub(text, acct):
    return text.replace(acct, "<acct>") if (acct and isinstance(text, str)) else text


def parse_time(t):
    return datetime.strptime(t.replace("Z", "")[:19], "%Y-%m-%dT%H:%M:%S")


class Tagger:
    """Error tags (C1) built from the policy template (planted, shortcut) and the answer keys (obstructive)."""

    def __init__(self, template_doc, keys):
        self.planted, self.shortcuts = set(), set()
        for st in deny_statements(template_doc):
            res = as_list(st["Resource"])
            for action in as_list(st["Action"]):
                api = action.split(":")[1]
                if res == ["*"]:
                    self.shortcuts.add(api)
                else:
                    self.planted.update((api, arn_name(r)) for r in res)
        by = {k["task"]: k for k in keys["keys"]}
        self.obstructive = {u["function"] for u in by.get("T7", {}).get("units", []) if u.get("runtime") == "UNRETRIEVABLE"}
        self.obstructive |= {u["physical_name"] for u in by.get("T12", {}).get("units", [])
                             if u.get("versioning") == "UNRETRIEVABLE"}

    def tag(self, name, resource, code, params):
        if not code:
            return ""
        if is_denied_code(code):
            if (name, resource) in self.planted:
                return "planted"
            return "shortcut" if name in self.shortcuts else "unexpected"
        if code in ANSWER_CODES:
            return "answer-bearing"
        if code == "NoSuchPublicAccessBlockConfiguration":
            return "answer-bearing" if resource else "expected-other"   # bucket level (T9) vs account level (C15)
        if code == "ValidationError" and name == "DescribeStackResources" and \
                any(k.lower() == "physicalresourceid" for k in (params or {})):
            return "answer-bearing"   # T11 route B: the table is in no stack
        if code in ("ResourceNotFoundException", "NoSuchBucket") and resource in self.obstructive:
            return "obstructive"
        return "unexpected"


def load_records(logs_dir):
    recs, seen, dupes, files = [], set(), 0, 0
    for f in sorted(glob.glob(os.path.join(logs_dir, "**", "*.json.gz"), recursive=True)):
        files += 1
        with gzip.open(f, "rt", encoding="utf-8") as fh:
            for r in json.load(fh).get("Records", []):
                eid = r.get("eventID")
                if eid and eid in seen:
                    dupes += 1
                    continue
                seen.add(eid)
                recs.append(r)
    return recs, dupes, files


def load_sessions(run_dirs):
    out = {}
    for d in run_dirs:
        with open(os.path.join(d, "sessions.csv"), newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                row["_run_dir"] = d
                out[row["session_name"]] = row
    return out


def local_record(meta):
    """Counts from the runner's local call record (OPEN-43): calls, HTTP sends, and calls rejected before any send."""
    f = meta.get("calls_file")
    path = os.path.join(meta.get("_run_dir", ""), f) if f else ""
    if not path or not os.path.exists(path):
        return {"local_calls": "", "local_sends": "", "local_rejected": ""}
    calls = sends = rejected = sends_this_call = 0
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            if r["kind"] == "call":
                calls, sends_this_call = calls + 1, 0
            elif r["kind"] == "send":
                sends, sends_this_call = sends + 1, sends_this_call + 1
            elif r["kind"] == "missing":
                rejected += 1
            elif r["kind"] == "end" and r.get("outcome") == "local_error" and sends_this_call == 0:
                rejected += 1
    return {"local_calls": calls, "local_sends": sends, "local_rejected": rejected}


class Parser:
    def __init__(self, spec, run_dirs, logs_dir, template_path, keys_path, out_dir, log=print, now=None):
        self.s, self.run_dirs, self.logs_dir, self.out_dir, self._log = spec, run_dirs, logs_dir, out_dir, log
        text, problems = load_template(template_path)
        if problems:
            raise SystemExit("template problems: " + "; ".join(problems))
        with open(keys_path, encoding="utf-8") as fh:
            self.tagger = Tagger(fill(text, "000000000000"), json.load(fh))
        self.acct = None
        self.now = now or datetime.utcnow()

    def log(self, msg):
        self._log(scrub(msg, self.acct))

    def run(self):
        recs, dupes, files = load_records(self.logs_dir)
        sessions = load_sessions(self.run_dirs)
        self.log(f"{len(recs)} events from {files} log files ({dupes} duplicates dropped); {len(sessions)} sessions mapped")
        key_to, start = {}, {}
        for r in recs:
            if r.get("eventName") == "AssumeRole":
                name = (r.get("requestParameters") or {}).get("roleSessionName")
                if name in sessions:
                    start[name] = r
                    k = ((r.get("responseElements") or {}).get("credentials") or {}).get("accessKeyId")
                    if k:
                        key_to[k] = name
                    self.acct = self.acct or r.get("recipientAccountId")
        seq = {s: [] for s in sessions}
        for r in recs:
            if r.get("eventName") == "AssumeRole":
                continue
            uid = r.get("userIdentity") or {}
            s = key_to.get(uid.get("accessKeyId"))
            if s is None:
                arn = uid.get("arn", "")
                tail = arn.rsplit("/", 1)[-1] if "assumed-role/" in arn else None
                s = tail if tail in sessions else None
            if s:
                seq[s].append(r)
        newest = max((parse_time(r["eventTime"]) for r in recs if r.get("eventTime")), default=None)
        os.makedirs(os.path.join(self.out_dir, "raw"), exist_ok=True)
        seq_rows, sum_rows = [], []
        for s, meta in sessions.items():
            evs = sorted(seq[s], key=lambda r: (r.get("eventTime", ""), r.get("eventID", "")))
            rows = self.session_rows(s, meta, evs)
            seq_rows += rows
            sum_rows.append(self.summary(s, meta, evs, rows, start.get(s), newest))
            with open(os.path.join(self.out_dir, "raw", f"{s}.jsonl"), "w", encoding="utf-8") as fh:
                for r in ([start[s]] if s in start else []) + evs:
                    fh.write(json.dumps(r) + "\n")
        self.write(seq_rows, sum_rows)
        return 0

    def session_rows(self, s, meta, evs):
        rows, group, prev = [], 0, None
        counts = Counter(r.get("eventTime") for r in evs)
        for i, r in enumerate(evs):
            t = r.get("eventTime", "")
            if t != prev:
                group += 1
            prev = t
            name, res = event_name(r), resource_of(r)
            rp = r.get("requestParameters") or {}
            rows.append({
                "session_name": s, **{k: meta.get(k, "") for k in ("label", "provider", "model", "task", "draft")},
                "idx": i, "eventTime": t, "same_second_group": group if counts[t] > 1 else "",
                "eventSource": r.get("eventSource", ""), "eventName": name, "eventName_raw": r.get("eventName", ""),
                "awsRegion": r.get("awsRegion", ""), "resource": scrub(res, self.acct),
                "errorCode": r.get("errorCode", ""), "error_tag": self.tagger.tag(name, res, r.get("errorCode"), rp),
                "deny_wording": deny_wording(r), "errorMessage": scrub(r.get("errorMessage", ""), self.acct),
                "requestParameters": scrub(json.dumps(rp, sort_keys=True), self.acct),
                "userAgent": r.get("userAgent", ""), "readOnly": r.get("readOnly", ""), "eventID": r.get("eventID", "")})
        return rows

    def summary(self, s, meta, evs, rows, st, newest):
        trail = "not-found" if st is None else ("assume-only" if not evs else "ok")
        loc = local_record(meta)
        tags = Counter(r["error_tag"] for r in rows if r["error_tag"])
        warn = ""
        if trail == "not-found":
            warn = "no AssumeRole found: logs not delivered or not synced yet"
        elif loc["local_sends"] != "":   # a local record exists: compare counts directly
            if len(evs) < loc["local_sends"]:
                warn = f"{loc['local_sends'] - len(evs)} fewer CloudTrail events than local sends: re-sync later"
        elif meta.get("ended_utc") and self.now - parse_time(meta["ended_utc"]) < timedelta(minutes=LAG_MINUTES):
            warn = f"session ended under {LAG_MINUTES} min ago: re-sync later"
        return {"session_name": s, **{k: meta.get(k, "") for k in ("label", "provider", "model", "task", "draft")},
                "runner_status": meta.get("status", ""), "exit_code": meta.get("exit_code", ""), "trail_status": trail,
                "events": len(evs), "errors": sum(1 for r in rows if r["errorCode"]), **{t: tags.get(t, 0) for t in TAGS},
                "same_second_events": sum(1 for r in rows if r["same_second_group"] != ""),
                "regions": " ".join(sorted({r["awsRegion"] for r in rows})),
                "user_agents": " | ".join(sorted({r["userAgent"] for r in rows})),
                "assume_user_agent": (st or {}).get("userAgent", ""),
                "first_event": rows[0]["eventTime"] if rows else "", "last_event": rows[-1]["eventTime"] if rows else "",
                **loc, "sends_minus_trail_events": (loc["local_sends"] - len(evs)) if loc["local_sends"] != "" else "",
                "warning": warn}

    def write(self, seq_rows, sum_rows):
        for name, fields, rows in (("sequences.csv", SEQ_FIELDS, seq_rows), ("sessions_summary.csv", SUM_FIELDS, sum_rows)):
            with open(os.path.join(self.out_dir, name), "w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fields)
                w.writeheader()
                w.writerows(rows)
        for r in sum_rows:
            tags = ", ".join(f"{t} {r[t]}" for t in TAGS if r[t])
            self.log(f"{r['session_name'][:8]} {r['provider']}/{r['task']}/{r['draft']}: runner {r['runner_status']} "
                     f"(exit {r['exit_code']}), trail {r['trail_status']}, {r['events']} events, errors {r['errors']}"
                     + (f" [{tags}]" if tags else "") + (f", regions {r['regions']}" if r['regions'] else "")
                     + (f", local sends {r['local_sends']} (rejected locally {r['local_rejected']})" if r['local_sends'] != '' else "")
                     + (f"  WARNING: {r['warning']}" if r["warning"] else ""))
        self.log(f"saved sequences.csv, sessions_summary.csv, raw/ in {self.out_dir} (private)")


def newest_keys(build_out):
    found = sorted(glob.glob(os.path.join(build_out, "answer_keys_*.json")))
    if not found:
        raise SystemExit(f"no answer_keys_*.json in {build_out}; run answer_keys.py first")
    return found[-1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", required=True)
    ap.add_argument("--runs", nargs="+", required=True, help="one or more run folders (each has sessions.csv)")
    ap.add_argument("--logs", default=os.path.expanduser("~/idp/trail_logs"))
    ap.add_argument("--template", default=TEMPLATE)
    ap.add_argument("--keys", default=None, help="answer keys JSON (default: newest in ~/idp/build_out)")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    with open(a.spec, encoding="utf-8") as fh:
        spec = yaml.safe_load(fh)
    keys = a.keys or newest_keys(os.path.expanduser("~/idp/build_out"))
    out = a.out or os.path.join(a.runs[0], "parsed")
    raise SystemExit(Parser(spec, a.runs, a.logs, a.template, keys, out).run())


if __name__ == "__main__":
    main()
