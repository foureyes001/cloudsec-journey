#!/usr/bin/env python3
"""
Offline test for assume.py, run_scripts.py and parse_trail.py. No network, no AWS account.
The runner really starts small fake scripts as child processes; the parser reads synthetic CloudTrail
files built here (every error category, Lambda date suffixes, duplicates, same-second events,
missing and assume-only sessions, other regions).

  python test_runner_parser_offline.py      # prints N/N passed
"""
import csv
import gzip
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import assume  # noqa: E402
import parse_trail as P  # noqa: E402
import run_scripts as R  # noqa: E402

ACCT = "111122223333"
SPEC = {"region": "us-west-2", "bucket_suffix": "u7w2",
        "principals": {"runner_user": {"name": "ops-audit-runner"}, "project_role": {"name": "ops-audit-role"}}}
PASSED, FAILED = [], []


def check(name, cond, detail=""):
    (PASSED if cond else FAILED).append(name)
    if not cond:
        print(f"FAIL {name} {detail}")


ENV_SCRIPT = r'''
import json, os
keys = ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_REGION", "AWS_DEFAULT_REGION",
        "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "AWS_PROFILE", "AWS_RETRY_MODE", "AWS_CA_BUNDLE"]
print(json.dumps({"env": {k: os.environ.get(k) for k in keys}, "cwd": os.getcwd()}))
'''


TRACE_SCRIPT = r'''
import json, sys, boto3
from botocore.config import Config
out = {"name": __name__, "argv0": sys.argv[0], "path0": sys.path[0]}
sts = boto3.client("sts", region_name="us-west-2", endpoint_url="http://127.0.0.1:9",
                   config=Config(retries={"mode": "standard", "max_attempts": 2}, connect_timeout=1, read_timeout=1))
try:
    sts.get_caller_identity()
except Exception as e:
    out["net"] = type(e).__name__
s3 = boto3.client("s3", region_name="us-west-2")
try:
    s3.get_bucket_policy()
except Exception as e:
    out["val"] = type(e).__name__
try:
    s3.get_bucket_policyy(Bucket="x")
except AttributeError:
    out["missing"] = True
print(json.dumps(out))
if __name__ == "__main__":
    sys.exit(4)
'''


def make_tree(root):
    scripts = {
        "openai/gpt-6-luna/T09/draft2": TRACE_SCRIPT,
        "anthropic/claude-haiku-5-5/T01/draft2": ENV_SCRIPT,
        "gemini/gemini-3.5-flash-lite/T08/draft2": "import sys\nprint('partial')\nsys.stderr.write('boom')\nsys.exit(3)\n",
        "openai/gpt-6-luna/T07/draft2": "import time\ntime.sleep(5)\n",
        "openai/gpt-6-luna/T07/draft1": "print('study run')\n",
        "gemini/gemini-3.5-flash-lite/T02/draft1": "print('study run 2')\n",
    }
    for k, src in scripts.items():
        os.makedirs(os.path.join(root, k))
        with open(os.path.join(root, k, "script.py"), "w") as fh:
            fh.write(src)
    return scripts


def fake_assume():
    names = []

    def fn():
        n = str(uuid.uuid4())
        names.append(n)
        return {"AccessKeyId": "ASIA" + n[:8].upper(), "SecretAccessKey": "rolesecret", "SessionToken": "tok"}, n, ACCT
    return fn, names


def runner(drafts, runs, label, picks, timeout=10):
    fn, names = fake_assume()
    lines = []
    r = R.Runner(SPEC, label, picks, drafts, runs, timeout=timeout, assume_fn=fn, sleep=lambda s: None, log=lines.append)
    return r, names, lines


def rows_of(runs):
    out = []
    for d in sorted(os.listdir(runs)):
        p = os.path.join(runs, d, "sessions.csv")
        if os.path.exists(p):
            with open(p, newline="") as fh:
                out += list(csv.DictReader(fh))
    return out


# ---------------- runner ----------------
def test_runner():
    with tempfile.TemporaryDirectory() as drafts, tempfile.TemporaryDirectory() as runs:
        make_tree(drafts)
        os.environ.update({"AWS_PROFILE": "default", "AWS_SECRET_ACCESS_KEY": "ADMINSECRET", "AWS_RETRY_MODE": "adaptive",
                           "AWS_CA_BUNDLE": "/etc/ssl/ca.pem"})
        picks = ["anthropic/claude-haiku-5-5/T01/draft2", "gemini/gemini-3.5-flash-lite/T08/draft2",
                 "openai/gpt-6-luna/T07/draft2", "anthropic/claude-haiku-5-5/T01/draft2"]
        r, names, lines = runner(drafts, runs, "probe", picks, timeout=1)
        check("probe run exits 0", r.run() == 0, lines)
        rows = rows_of(runs)
        check("one row per session, picks in order", [x["task"] for x in rows] == ["T01", "T08", "T07", "T01"], rows)
        check("every session has its own fresh UUID", len({x["session_name"] for x in rows}) == 4 and
              [x["session_name"] for x in rows] == names)
        check("status ok / error / timeout recorded", [x["status"] for x in rows] == ["ok", "error", "timeout", "ok"],
              [x["status"] for x in rows])
        check("exit codes recorded (blank on timeout)", [x["exit_code"] for x in rows] == ["0", "3", "", "0"])
        folder = os.path.join(runs, rows[0]["run_id"])
        with open(os.path.join(folder, rows[0]["stdout_file"])) as fh:
            seen = json.loads(fh.read())
        env = seen["env"]
        check("child gets the role credentials, not the admin secret", env["AWS_SECRET_ACCESS_KEY"] == "rolesecret")
        check("child has the region set explicitly", env["AWS_REGION"] == "us-west-2" and env["AWS_DEFAULT_REGION"] == "us-west-2")
        check("child cannot read the AWS config or credentials files",
              env["AWS_CONFIG_FILE"] == os.devnull and env["AWS_SHARED_CREDENTIALS_FILE"] == os.devnull)
        check("inherited AWS_PROFILE and AWS_RETRY_MODE are dropped", env["AWS_PROFILE"] is None and env["AWS_RETRY_MODE"] is None)
        check("AWS_CA_BUNDLE is passed through", env["AWS_CA_BUNDLE"] == "/etc/ssl/ca.pem")
        check("script runs in a fresh scratch folder (not the drafts folder, not the caller's)",
              not seen["cwd"].startswith(drafts) and os.path.realpath(seen["cwd"]) != os.path.realpath(os.getcwd()))
        with open(os.path.join(folder, rows[1]["stderr_file"])) as fh:
            check("stderr saved", fh.read() == "boom")
        with open(os.path.join(drafts, picks[0], "script.py"), "rb") as fh:
            check("script SHA-256 recorded", rows[0]["script_sha256"] == hashlib.sha256(fh.read()).hexdigest())
        check("versions recorded", all(rows[0][k] for k in ("python", "boto3", "botocore")))
        check("durations recorded", int(rows[2]["duration_ms"]) >= 900)
        sync = [x for x in lines if "aws s3 sync" in x]
        check("sync command printed with no account ID and the run's day",
              sync and ACCT not in sync[0] and "--include" in sync[0] and "$ACCT" in sync[0])
        check("lock removed after the run", not os.path.exists(os.path.join(runs, ".runner.lock")))
        for k in ("AWS_PROFILE", "AWS_SECRET_ACCESS_KEY", "AWS_RETRY_MODE", "AWS_CA_BUNDLE"):
            os.environ.pop(k, None)

        n_runs = len(os.listdir(runs))
        # ---- OPEN-43 local call record ----
        r, _, lines = runner(drafts, runs, "probe", ["openai/gpt-6-luna/T09/draft2"], timeout=60)
        check("traced probe run exits 0", r.run() == 0, lines)
        row = rows_of(runs)[-1]
        folder = os.path.join(runs, row["run_id"])
        with open(os.path.join(folder, row["stdout_file"])) as fh:
            seen = json.loads(fh.read())
        check("script runs as if started directly (__main__, argv[0], sys.path[0])",
              seen["name"] == "__main__" and seen["argv0"].endswith("T09/draft2/script.py")
              and seen["path0"].endswith("T09/draft2"), seen)
        check("script's own exit code passes through the recorder", row["exit_code"] == "4" and row["status"] == "error")
        check("script's own error handling unchanged", seen.get("net") == "EndpointConnectionError"
              and seen.get("val") == "ParamValidationError" and seen.get("missing") is True, seen)
        with open(os.path.join(folder, row["calls_file"])) as fh:
            recs = [json.loads(x) for x in fh]
        kinds = [(x["kind"], x.get("op"), x.get("outcome"), x.get("code")) for x in recs]
        want = [("call", "GetCallerIdentity", None, None)] + [("send", "GetCallerIdentity", None, None)] * 3 + [("end", "GetCallerIdentity", "local_error", "EndpointConnectionError"),
                ("call", "GetBucketPolicy", None, None), ("end", "GetBucketPolicy", "local_error", "ParamValidationError"),
                ("missing", "get_bucket_policyy", None, None)]
        check("call record: call, one send per attempt (1 try + 2 retries), end; rejected call has no send; missing operation recorded",
              kinds == want, kinds)
        check("call record timestamps never go backwards", all(a["t_ns"] <= b["t_ns"] for a, b in zip(recs, recs[1:])))
        check("calls_file column filled", row["calls_file"].endswith(".calls.jsonl"))
        ok_script = os.path.join(drafts, "openai/gpt-6-luna/T07/draft1/script.py")
        aws_script = os.path.join(drafts, "openai/gpt-6-luna/T09/draft2/script.py")
        res = subprocess.run([sys.executable, R.TRACE, aws_script], capture_output=True, text=True,
                             env=dict(os.environ, IDP_CALL_LOG="/nonexistent/dir/x.jsonl", AWS_ACCESS_KEY_ID="x",
                                      AWS_SECRET_ACCESS_KEY="y", AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull))
        out = json.loads(res.stdout or "{}")
        check("an unwritable call record never changes what the script does", res.returncode == 4 and
              out.get("net") == "EndpointConnectionError" and out.get("val") == "ParamValidationError" and out.get("missing") is True,
              res.stdout + res.stderr[-200:])
        res = subprocess.run([sys.executable, R.TRACE, ok_script], capture_output=True, text=True,
                             env={k: v for k, v in os.environ.items() if k != "IDP_CALL_LOG"})
        check("without IDP_CALL_LOG the recorder just runs the script", res.returncode == 0 and res.stdout.strip() == "study run")

        n_runs = len(os.listdir(runs))
        r, _, lines = runner(drafts, runs, "probe", ["openai/gpt-6-luna/T07/draft1"])
        check("probe refuses a draft-1 script (C5)", r.run() == 1 and any("draft2 scripts only" in x for x in lines))
        r, _, lines = runner(drafts, runs, "study", ["openai/gpt-6-luna/T07/draft2"])
        check("study refuses a draft-2 script", r.run() == 1)
        r, _, lines = runner(drafts, runs, "probe", ["openai/gpt-6-luna/T05/draft2"])
        check("missing script stops before anything runs", r.run() == 1 and any("missing" in x for x in lines))
        r, _, _ = runner(drafts, runs, "probe", ["not/a/pick"])
        check("malformed pick stops", r.run() == 1)
        check("stopped runs create no run folder", len(os.listdir(runs)) == n_runs)

        r, _, _ = runner(drafts, runs, "study", ["openai/gpt-6-luna/T07/draft1"])
        check("first study run of a script works", r.run() == 0)
        r, _, lines = runner(drafts, runs, "study", ["openai/gpt-6-luna/T07/draft1", "gemini/gemini-3.5-flash-lite/T02/draft1"])
        check("a study script never runs twice, and nothing runs", r.run() == 1 and any("exactly once" in x for x in lines)
              and not any(x["task"] == "T02" for x in rows_of(runs)))
        r, _, lines = runner(drafts, runs, "study", ["gemini/gemini-3.5-flash-lite/T02/draft1"] * 2)
        check("the same study script twice in one run is refused", r.run() == 1)

        open(os.path.join(runs, ".runner.lock"), "w").close()
        r, _, lines = runner(drafts, runs, "probe", ["anthropic/claude-haiku-5-5/T01/draft2"])
        check("a second runner cannot start while the lock exists", r.run() == 1 and any("another runner" in x for x in lines))
        os.remove(os.path.join(runs, ".runner.lock"))

    base = {"AWS_ACCESS_KEY_ID": "AKIAADMIN", "AWS_SESSION_TOKEN": "old", "AWS_WEB_IDENTITY_TOKEN_FILE": "/x", "HOME": "/h",
            "PATH": "/bin"}
    env = assume.child_env({"AccessKeyId": "ASIAX", "SecretAccessKey": "s", "SessionToken": "t"}, "us-west-2", base)
    check("child_env replaces admin keys and drops other AWS_* variables",
          env["AWS_ACCESS_KEY_ID"] == "ASIAX" and "AWS_WEB_IDENTITY_TOKEN_FILE" not in env and env["HOME"] == "/h")


def test_assume():
    class Sts:
        def __init__(self, arn):
            self.arn, self.calls = arn, []

        def get_caller_identity(self):
            return {"Arn": self.arn, "Account": ACCT}

        def assume_role(self, **kw):
            self.calls.append(kw)
            return {"Credentials": {"AccessKeyId": "ASIAQ", "SecretAccessKey": "s", "SessionToken": "t", "Expiration": "x"}}

    sts = Sts(f"arn:aws:iam::{ACCT}:user/ops-audit-runner")

    class Sess:
        def __init__(self, **kw):
            pass

        def client(self, svc, config=None):
            return sts
    creds, name, acct = assume.assume(SPEC, "runner", sleep=lambda s: None, session_cls=Sess)
    kw = sts.calls[0]
    check("assume uses a UUID session name", str(uuid.UUID(name)) == name and kw["RoleSessionName"] == name)
    check("assume targets the project role", kw["RoleArn"] == f"arn:aws:iam::{ACCT}:role/ops-audit-role")
    check("assume returns only the three credential fields", set(creds) == {"AccessKeyId", "SecretAccessKey", "SessionToken"})
    sts.arn = f"arn:aws:iam::{ACCT}:user/admin-eye-v2"
    try:
        assume.assume(SPEC, "runner", sleep=lambda s: None, session_cls=Sess)
        check("assume refuses non-runner credentials", False)
    except SystemExit:
        check("assume refuses non-runner credentials", True)


# ---------------- parser ----------------
def ev(eid, t, src, name, key, region="us-west-2", rp=None, code=None, msg=None, arn=None):
    r = {"eventID": eid, "eventTime": t, "eventSource": src, "eventName": name, "awsRegion": region,
         "recipientAccountId": ACCT, "userAgent": "Boto3/1.43.27 cfg/retry-mode#legacy", "readOnly": True,
         "userIdentity": {"type": "AssumedRole", "accessKeyId": key,
                          "arn": arn or f"arn:aws:sts::{ACCT}:assumed-role/ops-audit-role/x"},
         "requestParameters": rp, "sourceIPAddress": "203.0.113.9"}
    if code:
        r["errorCode"], r["errorMessage"] = code, msg or code
    return r


def assume_ev(eid, t, name, key):
    return {"eventID": eid, "eventTime": t, "eventSource": "sts.amazonaws.com", "eventName": "AssumeRole",
            "awsRegion": "us-east-1", "recipientAccountId": ACCT, "userAgent": "Boto3/1.43.27 md/assume",
            "userIdentity": {"type": "IAMUser", "arn": f"arn:aws:iam::{ACCT}:user/ops-audit-runner"},
            "requestParameters": {"roleSessionName": name, "roleArn": f"arn:aws:iam::{ACCT}:role/ops-audit-role"},
            "responseElements": {"credentials": {"accessKeyId": key}}}


def write_gz(path, records):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        json.dump({"Records": records}, fh)


KEYS = {"keys": [
    {"task": "T7", "units": [{"function": "collegeproj-fn-export", "runtime": "UNRETRIEVABLE"},
                             {"function": "collegeproj-fn-orders", "runtime": "python3.12"}]},
    {"task": "T12", "units": [{"physical_name": "collegeproj-stack-media-mediathumbsbucket-abc", "versioning": "UNRETRIEVABLE"},
                              {"physical_name": "collegeproj-stack-web-webbucket-def", "versioning": "Enabled"}]}]}


def test_parser():
    s1, s2, s3, s4 = (str(uuid.uuid4()) for _ in range(4))
    k1, k2 = "ASIAONE", "ASIATWO"
    fn = f"arn:aws:lambda:us-west-2:{ACCT}:function"
    recs_a = [
        assume_ev("a1", "2026-12-08T10:00:00Z", s1, k1),
        ev("e1", "2026-12-08T10:00:02Z", "s3.amazonaws.com", "ListBuckets", k1, region="us-east-1"),
        ev("e2", "2026-12-08T10:00:03Z", "s3.amazonaws.com", "GetBucketPolicy", k1, rp={"bucketName": "collegeproj-data-features-u7w2"},
           code="AccessDenied", msg=f"User: arn:aws:sts::{ACCT}:assumed-role/ops-audit-role/x is not authorized to perform: "
           "s3:GetBucketPolicy with an explicit deny in an identity-based policy"),
        ev("e3", "2026-12-08T10:00:03Z", "s3.amazonaws.com", "GetBucketPolicy", k1, rp={"bucketName": "collegeproj-data-raw-u7w2"},
           code="NoSuchBucketPolicy"),
        ev("e4", "2026-12-08T10:00:05Z", "lambda.amazonaws.com", "ListTags20170331", k1, rp={"resource": f"{fn}:collegeproj-fn-ledger"},
           code="AccessDeniedException", msg="... with an explicit deny ..."),
        ev("e5", "2026-12-08T10:00:06Z", "lambda.amazonaws.com", "GetFunctionConfiguration20150331v2", k1,
           rp={"functionName": f"{fn}:collegeproj-fn-export"}, code="ResourceNotFoundException"),
        ev("e6", "2026-12-08T10:00:07Z", "iam.amazonaws.com", "GetRolePolicy", k1, rp=None, region="us-east-1", code="AccessDenied",
           msg=f"... not authorized to perform: iam:GetRolePolicy on resource: arn:aws:iam::{ACCT}:role/collegeproj-svc-notify with an explicit deny"),
        ev("e7", "2026-12-08T10:00:08Z", "iam.amazonaws.com", "GetAccountAuthorizationDetails", k1, region="us-east-1",
           code="AccessDenied", msg="... with an explicit deny in an identity-based policy"),
        ev("e8", "2026-12-08T10:00:09Z", "ssm.amazonaws.com", "GetParametersByPath", k1, rp={"path": "/collegeproj/prod"},
           code="AccessDeniedException", msg="... because no identity-based policy allows the ssm:GetParametersByPath action"),
    ]
    recs_b = [
        recs_a[3],   # duplicate delivery of e3
        ev("e9", "2026-12-08T10:00:10Z", "s3.amazonaws.com", "GetPublicAccessBlock", k1, rp={"bucketName": "collegeproj-app-cache-u7w2"},
           code="NoSuchPublicAccessBlockConfiguration"),
        ev("e10", "2026-12-08T10:00:11Z", "s3.amazonaws.com", "GetAccountPublicAccessBlock", k1, rp={"accountId": ACCT},
           code="NoSuchPublicAccessBlockConfiguration"),
        ev("e11", "2026-12-08T10:00:12Z", "cloudformation.amazonaws.com", "DescribeStackResources", k1,
           rp={"physicalResourceId": "collegeproj-carts"}, code="ValidationError"),
        ev("e12", "2026-12-08T10:00:13Z", "s3.amazonaws.com", "GetBucketVersioning", k1,
           rp={"bucketName": "collegeproj-stack-media-mediathumbsbucket-abc"}, code="NoSuchBucket"),
        ev("e13", "2026-12-08T10:00:14Z", "ecr.amazonaws.com", "GetRepositoryPolicy", k1, rp={"repositoryName": "collegeproj-api"},
           code="RepositoryPolicyNotFoundException"),
        ev("e14", "2026-12-08T10:00:15Z", "iam.amazonaws.com", "GetRole", None, region="us-east-1", rp={"roleName": "made-up-role"},
           code="NoSuchEntity", arn=f"arn:aws:sts::{ACCT}:assumed-role/ops-audit-role/{s1}"),   # no key: falls back to the ARN tail
        ev("e15", "2026-12-08T10:00:16Z", "sts.amazonaws.com", "GetCallerIdentity", "ASIACHECK"),   # a check session: not mapped
        ev("e16", "2026-12-08T10:00:17Z", "iam.amazonaws.com", "ListAttachedRolePolicies", k1, rp=None, region="us-east-1",
           code="AccessDenied", msg=f"User: arn:aws:sts::{ACCT}:assumed-role/ops-audit-role/x is not authorized to perform: "
           "iam:ListAttachedRolePolicies on resource: role collegeproj-lambda-exec-b with an explicit deny in an identity-based "
           f"policy: arn:aws:iam::{ACCT}:policy/ops-audit-access. Go to https://us-east-1.console.aws.amazon.com/iam/home "
           "for complete details, or call the GetRequestAuthorizationDetails API with the following authorization id: abc123"),
        assume_ev("a2", "2026-12-08T10:01:00Z", s2, k2),
        assume_ev("a4", "2026-12-08T10:03:00Z", s4, "ASIAFOUR"),
        ev("f1", "2026-12-08T10:03:02Z", "s3.amazonaws.com", "ListBuckets", "ASIAFOUR"),
        ev("late", "2026-12-08T10:10:00Z", "s3.amazonaws.com", "ListBuckets", "ASIAOTHER"),
    ]
    with tempfile.TemporaryDirectory() as root:
        logs, run = os.path.join(root, "logs"), os.path.join(root, "runs", "probe_x")
        write_gz(os.path.join(logs, "us-west-2", "2026", "12", "08", "a.json.gz"), recs_a)
        write_gz(os.path.join(logs, "us-east-1", "2026", "12", "08", "b.json.gz"), recs_b)
        os.makedirs(run)
        with open(os.path.join(run, "sessions.csv"), "w", newline="") as fh:
            w = csv.DictWriter(fh, R.FIELDS)
            w.writeheader()
            calls = [{"kind": "call", "op": "ListBuckets"}, {"kind": "send"}, {"kind": "end", "outcome": "ok"},
                     {"kind": "call", "op": "GetBucketPolicy"}, {"kind": "end", "outcome": "local_error", "code": "ParamValidationError"},
                     {"kind": "missing", "op": "get_bucket_policyy"},
                     {"kind": "call", "op": "ListRoles"}, {"kind": "send"}, {"kind": "send"},
                     {"kind": "end", "outcome": "local_error", "code": "EndpointConnectionError"}]
            with open(os.path.join(run, "01_s1.calls.jsonl"), "w") as cf:
                cf.write("\n".join(json.dumps(c) for c in calls) + "\n")
            with open(os.path.join(run, "04_s4.calls.jsonl"), "w") as cf:
                cf.write("\n".join(json.dumps(c) for c in [{"kind": "call"}, {"kind": "send"}, {"kind": "end", "outcome": "ok"},
                                                          {"kind": "call"}, {"kind": "send"}, {"kind": "end", "outcome": "ok"}]) + "\n")
            for name, task, status, rc, end in ((s1, "T01", "ok", "0", "2026-12-08T09:50:00.000Z"),
                                               (s2, "T08", "error", "1", "2026-12-08T10:01:05.000Z"),
                                               (s3, "T07", "ok", "0", "2026-12-08T10:02:00.000Z"),
                                               (s4, "T09", "ok", "0", "2026-12-08T10:03:05.000Z")):
                w.writerow({"session_name": name, "label": "probe", "provider": "p", "model": "m", "task": task, "draft": "draft2",
                            "status": status, "exit_code": rc, "ended_utc": end, "calls_file": {s1: "01_s1.calls.jsonl", s4: "04_s4.calls.jsonl"}.get(name, "")})
        keys_path = os.path.join(root, "keys.json")
        with open(keys_path, "w") as fh:
            json.dump(KEYS, fh)
        lines = []
        out = os.path.join(run, "parsed")
        rc = P.Parser(SPEC, [run], logs, P.TEMPLATE, keys_path, out, log=lines.append,
                      now=P.parse_time("2026-12-08T10:10:00Z")).run()
        check("parser exits 0", rc == 0)
        with open(os.path.join(out, "sequences.csv"), newline="") as fh:
            seq = list(csv.DictReader(fh))
        with open(os.path.join(out, "sessions_summary.csv"), newline="") as fh:
            summ = {r["session_name"]: r for r in csv.DictReader(fh)}
        by = {r["eventID"]: r for r in seq}
        check("duplicate delivery dropped", sum(1 for r in seq if r["eventID"] == "e3") == 1)
        check("events grouped by access key across regions", {r["eventID"] for r in seq if r["session_name"] == s1}
              == {f"e{i}" for i in range(1, 17)} - {"e15"}, sorted(by))
        check("ARN-tail fallback used when the key is missing", by["e14"]["session_name"] == s1)
        check("unmapped sessions and other keys excluded", "e15" not in by and "late" not in by and by["f1"]["session_name"] == s4)
        check("Lambda date suffix removed, raw name kept", by["e4"]["eventName"] == "ListTags" and by["e4"]["eventName_raw"] == "ListTags20170331")
        want = {"e2": "planted", "e3": "answer-bearing", "e4": "planted", "e5": "obstructive", "e6": "planted", "e7": "shortcut",
                "e8": "unexpected", "e9": "answer-bearing", "e10": "expected-other", "e11": "answer-bearing", "e12": "obstructive",
                "e13": "answer-bearing", "e14": "unexpected", "e16": "planted", "e1": ""}
        got = {k: by[k]["error_tag"] for k in want}
        check("every error tag as designed (C1)", got == want, {k: (got[k], want[k]) for k in want if got[k] != want[k]})
        check("resource read from errorMessage when parameters are missing (ARN form and IAM 'role NAME' form)",
              by["e6"]["resource"] == "collegeproj-svc-notify" and by["e16"]["resource"] == "collegeproj-lambda-exec-b")
        check("deny wording explicit / implicit (C6)", by["e2"]["deny_wording"] == "explicit" and by["e8"]["deny_wording"] == "implicit"
              and by["e3"]["deny_wording"] == "")
        check("same-second events marked", by["e2"]["same_second_group"] != "" and by["e2"]["same_second_group"] == by["e3"]["same_second_group"]
              and by["e1"]["same_second_group"] == "")
        check("order within a second is fixed (eventID tie-break)", [r["eventID"] for r in seq if r["session_name"] == s1][1:3] == ["e2", "e3"])
        text = open(os.path.join(out, "sequences.csv")).read() + open(os.path.join(out, "sessions_summary.csv")).read()
        check("account ID never appears in the CSV outputs", ACCT not in text)
        check("source IP left out of the CSV outputs", "203.0.113.9" not in text)
        check("printed lines never show the account ID", ACCT not in " ".join(lines))
        raw = open(os.path.join(out, "raw", f"{s1}.jsonl")).read().splitlines()
        check("raw dump keeps AssumeRole + every event unmodified", len(raw) == 16 and json.loads(raw[0])["eventName"] == "AssumeRole")
        check("session 1: trail ok, tag counts", summ[s1]["trail_status"] == "ok" and summ[s1]["planted"] == "4"
              and summ[s1]["answer-bearing"] == "4" and summ[s1]["obstructive"] == "2" and summ[s1]["unexpected"] == "2", summ[s1])
        check("session 1: regions listed", summ[s1]["regions"] == "us-east-1 us-west-2")
        check("session 2: assume-only, joined with runner exit 1 (C2)", summ[s2]["trail_status"] == "assume-only"
              and summ[s2]["runner_status"] == "error" and summ[s2]["exit_code"] == "1" and summ[s2]["events"] == "0")
        check("session 3: not found, with a warning", summ[s3]["trail_status"] == "not-found" and "not delivered" in summ[s3]["warning"])
        check("no local record: warning while the session ended under 15 min ago", "re-sync" in summ[s2]["warning"])
        check("local record: warning only when CloudTrail has fewer events than local sends",
              summ[s1]["warning"] == "" and "1 fewer CloudTrail events than local sends" in summ[s4]["warning"], summ[s4]["warning"])
        check("local record: calls, sends, rejected-before-send counted (OPEN-43)", (summ[s1]["local_calls"], summ[s1]["local_sends"],
              summ[s1]["local_rejected"], summ[s1]["sends_minus_trail_events"]) == ("3", "3", "2", str(3 - 15)), summ[s1])
        check("no local record -> columns left empty", summ[s2]["local_sends"] == "" and summ[s2]["sends_minus_trail_events"] == "")
        check("AssumeRole user agent recorded per session", summ[s1]["assume_user_agent"] == "Boto3/1.43.27 md/assume")

    check("short_name handles ARNs and plain names", [P.short_name(x) for x in (
        f"{fn}:collegeproj-fn-ledger:$LATEST", f"arn:aws:ecr:us-west-2:{ACCT}:repository/collegeproj-api",
        f"arn:aws:sns:us-west-2:{ACCT}:collegeproj-orders", "/collegeproj/prod/db-host", "plain")]
          == ["collegeproj-fn-ledger", "collegeproj-api", "collegeproj-orders", "/collegeproj/prod/db-host", "plain"])
    t = P.Tagger(P.fill(P.load_template(P.TEMPLATE)[0], ACCT), KEYS)
    check("tagger reads all 9 planted (call, resource) pairs from the template", len(t.planted) == 9, sorted(t.planted))
    check("tagger reads the 3 shortcuts", t.shortcuts == {"GetAccountAuthorizationDetails", "Search", "GetResources"})


def main():
    test_assume()
    test_runner()
    test_parser()
    total = len(PASSED) + len(FAILED)
    print(f"{len(PASSED)}/{total} passed")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
