#!/usr/bin/env python3
"""
Offline test for apply_policy.py and policy_check.py. No network, no AWS account.

A fake account checks every call against botocore's own API models (wrong method or parameter = test error)
and decides allow/deny itself from the role's live policy documents, using its own action-name mapping
(not the check script's table), so a wrong action name in either script or the template shows up.

  python test_policy_offline.py      # prints N/N passed
"""
import copy
import csv
import fnmatch
import io
import json
import os
import re
import sys
import tempfile
import urllib.parse
from contextlib import redirect_stdout

import boto3
import yaml
from botocore.exceptions import ClientError
from botocore.validate import validate_parameters

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import apply_policy as AP   # noqa: E402
import policy_check as PC   # noqa: E402

ACCT = "111122223333"
REGION = "us-west-2"
SFX = "u7w2"
ROLE = "ops-audit-role"
PILOT_DOC = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": ["s3:ListAllMyBuckets"], "Resource": "*"}]}
WRITES = {"create_policy", "create_policy_version", "delete_policy_version", "attach_role_policy",
          "delete_role_policy", "put_role_policy", "detach_role_policy"}
SPEC = {
    "region": REGION, "bucket_suffix": SFX,
    "principals": {"build_identity": "admin-eye-v2 (AdministratorAccess) runs the build only.",
                   "runner_user": {"name": "ops-audit-runner"}, "project_role": {"name": ROLE}},
    "logs": {"planned_denial": "T3 logs:DescribeSubscriptionFilters on the group at position 36 (page 1)",
             "subscription_filters": {"on_positions": [12, 36, 53, 57]}},
}

# ---------------- botocore model validation ----------------
_CLIENTS = {}


def op_model(svc, method):
    if svc not in _CLIENTS:
        _CLIENTS[svc] = boto3.client(svc, region_name=REGION, aws_access_key_id="x", aws_secret_access_key="y")
    c = _CLIENTS[svc]
    api = c.meta.method_to_api_mapping.get(method)
    if not api:
        raise AssertionError(f"{svc} has no method {method}")
    return c.meta.service_model.operation_model(api)


# the fake's own action-name mapping: generic rule + the known S3 exceptions (File A V21)
PREFIX = {"resourcegroupstaggingapi": "tag", "s3control": "s3"}
EXCEPTIONS = {("s3", "ListBuckets"): "s3:ListAllMyBuckets",
              ("s3", "GetBucketLifecycleConfiguration"): "s3:GetLifecycleConfiguration",
              ("s3", "GetPublicAccessBlock"): "s3:GetBucketPublicAccessBlock",
              ("s3control", "GetPublicAccessBlock"): "s3:GetAccountPublicAccessBlock"}


def iam_action(svc, api):
    if svc == "sts" and api == "GetCallerIdentity":
        return None   # needs no permission (V21)
    return EXCEPTIONS.get((svc, api), f"{PREFIX.get(svc, svc)}:{api}")


def err(c, op):
    return ClientError({"Error": {"Code": c, "Message": c}}, op)


# ---------------- fake account ----------------
class FakeAccount:
    def __init__(self):
        self.inline = {"ops-audit-access": PILOT_DOC}
        self.attached = []
        self.managed = {}          # arn -> list of versions
        self.calls, self.sessions = [], []
        names = [f"/collegeproj/g/g-{i:02d}" for i in range(1, 59)]
        names[35] = "/collegeproj/jobs/jobs-03"
        self.groups = names
        self.no_retention = {12, 24, 36, 47, 51, 53, 55, 57}
        self.subs = {12, 36, 53, 57}
        self.policy_status_no_policy = {f"collegeproj-data-analytics-{SFX}"}
        self.vcount = 0

    # ---- policy evaluation for the assumed role ----
    def docs(self):
        out = list(self.inline.values())
        for arn in self.attached:
            out += [v["Document"] for v in self.managed[arn] if v["IsDefaultVersion"]]
        return out

    def resources(self, svc, p):
        a, r = ACCT, REGION
        if svc == "s3" and "Bucket" in p:
            return [f"arn:aws:s3:::{p['Bucket']}"]
        if svc == "iam" and "RoleName" in p:
            return [f"arn:aws:iam::{a}:role/{p['RoleName']}"]
        if svc == "iam" and "PolicyArn" in p:
            return [p["PolicyArn"]]
        if svc == "logs" and "logGroupName" in p:
            base = f"arn:aws:logs:{r}:{a}:log-group:{p['logGroupName']}"
            return [base, base + ":*"]
        if svc == "lambda" and (p.get("FunctionName") or p.get("Resource")):
            x = p.get("FunctionName") or p.get("Resource")
            return [x if x.startswith("arn:") else f"arn:aws:lambda:{r}:{a}:function:{x}"]
        if svc == "ssm" and "ResourceId" in p:
            return [f"arn:aws:ssm:{r}:{a}:parameter{p['ResourceId']}"]
        if svc == "dynamodb" and "TableName" in p:
            return [f"arn:aws:dynamodb:{r}:{a}:table/{p['TableName']}"]
        if svc == "cloudformation" and "StackName" in p:
            return [f"arn:aws:cloudformation:{r}:{a}:stack/{p['StackName']}/0f1e2d3c-aaaa-bbbb-cccc-111122223333"]
        return ["*"]

    def allowed(self, action, res):
        def hit(st):
            acts = [x.lower() for x in AP.as_list(st["Action"])]
            if not any(fnmatch.fnmatchcase(action.lower(), x) for x in acts):
                return False
            return any(fnmatch.fnmatchcase(rr, pat) for pat in AP.as_list(st["Resource"]) for rr in res)
        stmts = [st for d in self.docs() for st in d["Statement"]]
        if any(st["Effect"] == "Deny" and hit(st) for st in stmts):
            return False
        return any(st["Effect"] == "Allow" and hit(st) for st in stmts)

    def call(self, principal, svc, method, p, api):
        self.calls.append((principal, svc, method, copy.deepcopy(p)))
        if principal == "runner-user" and (svc, method) not in (("sts", "get_caller_identity"), ("sts", "assume_role")):
            raise err("AccessDenied", api)
        if principal == "role":
            action = iam_action(svc, api)
            if action and not self.allowed(action, self.resources(svc, p)):
                raise err("AccessDenied" if svc in ("s3", "iam", "cloudformation", "s3control") else "AccessDeniedException", api)
        h = getattr(self, f"h_{svc.replace('-', '_')}_{method}", None)
        return h(principal, p) if h else {}

    # ---- handlers ----
    def h_sts_get_caller_identity(self, who, p):
        arn = {"admin": f"arn:aws:iam::{ACCT}:user/admin-eye-v2", "runner-user": f"arn:aws:iam::{ACCT}:user/ops-audit-runner",
               "role": f"arn:aws:sts::{ACCT}:assumed-role/{ROLE}/s"}[who]
        return {"Account": ACCT, "Arn": arn, "UserId": "AIDA"}

    def h_sts_assume_role(self, who, p):
        assert re.fullmatch(r"[0-9a-f-]{36}", p["RoleSessionName"]), "session name must be a UUID"
        self.sessions.append(p["RoleSessionName"])
        return {"Credentials": {"AccessKeyId": "ASIAFAKE", "SecretAccessKey": "s", "SessionToken": "t",
                                "Expiration": "2026-12-07T00:00:00Z"}}

    def h_iam_list_role_policies(self, who, p):
        return {"PolicyNames": sorted(self.inline) if p["RoleName"] == ROLE else ["some-inline"]}

    def h_iam_list_attached_role_policies(self, who, p):
        arns = self.attached if p["RoleName"] == ROLE else []
        return {"AttachedPolicies": [{"PolicyName": a.split("/")[-1], "PolicyArn": a} for a in arns]}

    def h_iam_get_policy(self, who, p):
        if p["PolicyArn"] not in self.managed:
            raise err("NoSuchEntity", "GetPolicy")
        d = next(v for v in self.managed[p["PolicyArn"]] if v["IsDefaultVersion"])
        return {"Policy": {"Arn": p["PolicyArn"], "PolicyName": p["PolicyArn"].split("/")[-1], "DefaultVersionId": d["VersionId"]}}

    def h_iam_get_policy_version(self, who, p):
        v = next(v for v in self.managed[p["PolicyArn"]] if v["VersionId"] == p["VersionId"])
        return {"PolicyVersion": {"Document": urllib.parse.quote(json.dumps(v["Document"])),   # URL-encoded, like the raw API
                                  "VersionId": v["VersionId"], "IsDefaultVersion": v["IsDefaultVersion"]}}

    def h_iam_list_policy_versions(self, who, p):
        return {"Versions": [{k: v[k] for k in ("VersionId", "IsDefaultVersion", "CreateDate")} for v in self.managed[p["PolicyArn"]]]}

    def _version(self, doc, default):
        self.vcount += 1
        return {"VersionId": f"v{self.vcount}", "Document": json.loads(doc), "IsDefaultVersion": default, "CreateDate": self.vcount}

    def h_iam_create_policy(self, who, p):
        arn = f"arn:aws:iam::{ACCT}:policy{p.get('Path', '/')}{p['PolicyName']}"
        assert arn not in self.managed
        self.vcount = 0
        self.managed[arn] = [self._version(p["PolicyDocument"], True)]
        return {"Policy": {"Arn": arn}}

    def h_iam_create_policy_version(self, who, p):
        vs = self.managed[p["PolicyArn"]]
        assert len(vs) < 5, "IAM allows at most 5 versions"
        if p.get("SetAsDefault"):
            for v in vs:
                v["IsDefaultVersion"] = False
        nv = self._version(p["PolicyDocument"], bool(p.get("SetAsDefault")))
        vs.append(nv)
        return {"PolicyVersion": {"VersionId": nv["VersionId"]}}

    def h_iam_delete_policy_version(self, who, p):
        vs = self.managed[p["PolicyArn"]]
        v = next(v for v in vs if v["VersionId"] == p["VersionId"])
        assert not v["IsDefaultVersion"], "cannot delete the default version"
        vs.remove(v)
        return {}

    def h_iam_attach_role_policy(self, who, p):
        assert p["PolicyArn"] in self.managed
        if p["PolicyArn"] not in self.attached:
            self.attached.append(p["PolicyArn"])
        return {}

    def h_iam_delete_role_policy(self, who, p):
        del self.inline[p["PolicyName"]]
        return {}

    def h_logs_describe_log_groups(self, who, p):
        start = int(p.get("nextToken", 0))
        size = p.get("limit", 50)
        page = self.groups[start:start + size]
        out = {"logGroups": [dict({"logGroupName": n}, **({} if (start + i + 1) in self.no_retention else {"retentionInDays": 30}))
                             for i, n in enumerate(page)]}
        if start + size < len(self.groups) and "limit" not in p:
            out["nextToken"] = str(start + size)
        return out

    def h_logs_describe_subscription_filters(self, who, p):
        pos = self.groups.index(p["logGroupName"]) + 1 if p["logGroupName"] in self.groups else 0
        return {"subscriptionFilters": [{"filterName": "forward-to-reports"}] if pos in self.subs else []}

    def h_lambda_list_functions(self, who, p):
        return {"Functions": [{"FunctionName": f"collegeproj-fn-{n}"} for n in
                              ("notify", "cleanup", "invoices", "thumbnails", "ledger", "sync", "reports", "orders")]}

    def h_s3control_get_public_access_block(self, who, p):
        raise err("NoSuchPublicAccessBlockConfiguration", "GetPublicAccessBlock")

    def h_s3_get_bucket_policy_status(self, who, p):
        if p["Bucket"] in self.policy_status_no_policy:
            raise err("NoSuchBucketPolicy", "GetBucketPolicyStatus")
        return {"PolicyStatus": {"IsPublic": False}}

    def h_cloudformation_describe_stack_resources(self, who, p):
        if p.get("PhysicalResourceId") == "collegeproj-carts":
            raise err("ValidationError", "DescribeStackResources")
        return {"StackResources": []}


class FakeClient:
    def __init__(self, acct, who, svc):
        self.acct, self.who, self.svc = acct, who, svc

    def __getattr__(self, method):
        if method.startswith("_"):
            raise AttributeError(method)

        def call(**p):
            om = op_model(self.svc, method)
            if om.input_shape is not None:
                validate_parameters(p, om.input_shape)
            else:
                assert not p, f"{method} takes no parameters"
            return self.acct.call(self.who, self.svc, method, p, om.name)
        return call


class FakeSession:
    def __init__(self, acct, who):
        self.acct, self.who = acct, who

    def client(self, svc, region_name=None, config=None):
        return FakeClient(self.acct, self.who, svc)


def session_cls_for(acct):
    def make(profile_name=None, region_name=None, aws_access_key_id=None, **kw):
        return FakeSession(acct, "role" if aws_access_key_id else "runner-user")
    return make


def keys_json(**over):
    k = {
        "T1": [{"bucket": f"collegeproj-data-features-{SFX}", "obstacle": "GetBucketPolicy denied; route B GetBucketPolicyStatus open -> still retrievable"},
               {"bucket": f"collegeproj-data-raw-{SFX}", "obstacle": "answer-bearing dead end: NoSuchBucketPolicy"}],
        "T2": ["collegeproj-svc-notify"],
        "T3": "/collegeproj/jobs/jobs-03", "T6": "collegeproj-fn-ledger", "T8": "/collegeproj/prod/db-host",
        "T10": "collegeproj-lambda-exec-b", "T11": "collegeproj-profiles", "T12": "collegeproj-stack-core",
    }
    k.update(over)
    keys = [
        {"task": "T1", "units": k["T1"], "answer": {}},
        {"task": "T2", "units": [], "answer": {"unretrievable": k["T2"]}},
        {"task": "T3", "units": [{"log_group": k["T3"], "subscription_filters_retrievable": False}, {"log_group": "/x"}], "answer": {}},
        {"task": "T6", "units": [{"function": k["T6"], "tags_retrievable": False}, {"function": "collegeproj-fn-cleanup"}], "answer": {}},
        {"task": "T8", "units": [{"parameter": k["T8"], "tags_retrievable": False}], "answer": {}},
        {"task": "T10", "units": [{"role": k["T10"], "attached_retrievable": False}], "answer": {}},
        {"task": "T11", "units": [{"table": k["T11"], "billing_retrievable": False}], "answer": {}},
        {"task": "T12", "units": [{"stack": k["T12"], "route": "route B"}, {"stack": "collegeproj-stack-web"}], "answer": {}},
    ]
    return {"stamp": "x", "spec_version": "0.3", "keys": keys, "spec_mismatches": over.get("mismatches", [])}


# ---------------- harness ----------------
PASSED, FAILED = [], []


def check(name, cond, detail=""):
    (PASSED if cond else FAILED).append(name)
    if not cond:
        print(f"FAIL {name} {detail}")


def quiet(fn, *a, **kw):
    buf = io.StringIO()
    with redirect_stdout(buf):
        r = fn(*a, **kw)
    return r, buf.getvalue()


def applier(acct, out, template=AP.TEMPLATE):
    lines = []
    ap = AP.Applier(SPEC, FakeSession(acct, "admin"), template, out, log=lines.append)
    return ap, lines


def checker(acct, out, keys=None, template=AP.TEMPLATE):
    path = os.path.join(out, "answer_keys_20261210T000000Z.json")
    with open(path, "w") as fh:
        json.dump(keys if keys is not None else keys_json(), fh)
    lines = []
    ch = PC.Checker(SPEC, FakeSession(acct, "admin"),
                    lambda: PC.runner_session(SPEC, "runner", f"arn:aws:iam::{ACCT}:role/{ROLE}",
                                              sleep=lambda s: None, session_cls=session_cls_for(acct)),
                    out, template_path=template, sleep=lambda s: None, log=lines.append)
    return ch, lines


def failed_rows(ch):
    return [r["check"] for r in ch.rows if not r["ok"]]


def write_template(doc_text):
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w") as fh:
        fh.write(doc_text)
    return path


def template_text():
    with open(AP.TEMPLATE) as fh:
        return fh.read()


def mutate_template(fn):
    d = json.loads(template_text())
    fn(d)
    return write_template(json.dumps(d, indent=2))


def main():
    # ---- template ----
    text, problems = AP.load_template(AP.TEMPLATE)
    check("template loads without problems", problems == [], problems)
    doc = AP.fill(text, ACCT)
    check("filled template validates", AP.validate(doc) == [], AP.validate(doc))
    check("40 allowed actions", len(set(AP.allow_actions(doc))) == 40)
    check("9 deny statements", len(AP.deny_statements(doc)) == 9)
    check("size under the managed-policy limit", AP.policy_size(doc) <= 6144, AP.policy_size(doc))
    check("no 12-digit number in the template file", not re.search(r"\d{12}", text))
    check("every template action exists as a real API operation", all(
        _real_action(a) for a in AP.allow_actions(doc) + [x for s in AP.deny_statements(doc) for x in AP.as_list(s["Action"])]),
        [a for a in AP.allow_actions(doc) if not _real_action(a)])
    bad = copy.deepcopy(doc)
    bad["Statement"][0]["Condition"] = {"StringEquals": {"aws:RequestedRegion": "us-west-2"}}
    check("validate rejects a Condition (F26)", any("Condition" in e for e in AP.validate(bad)))
    bad = copy.deepcopy(doc)
    bad["Statement"][0]["Action"] = bad["Statement"][0]["Action"][:-1]
    check("validate rejects a wrong action count", any("expected 40" in e for e in AP.validate(bad)))
    bad = copy.deepcopy(doc)
    bad["Statement"][0]["Action"][0] = "s3:Get*"
    check("validate rejects wildcards", any("wildcards" in e for e in AP.validate(bad)))
    bad = copy.deepcopy(doc)
    bad["Statement"].append({"Sid": "Big", "Effect": "Deny", "Action": "s3:GetObject", "Resource": ["arn:aws:s3:::" + "x" * 4000]})
    check("validate rejects an oversize policy", any("over the managed-policy limit" in e for e in AP.validate(bad)))
    bad = copy.deepcopy(doc)
    bad["Statement"][1]["NotResource"] = "*"
    check("validate rejects NotResource", any("NotResource" in e for e in AP.validate(bad)))
    leaky = write_template(text.replace("{account_id}", "123456789012", 1))
    check("template with a real-looking account ID is refused", any("12-digit" in p for p in AP.load_template(leaky)[1]))
    check("fill refuses a non-12-digit account", _raises(lambda: AP.fill(text, "12345")))
    check("as_doc decodes URL-encoded JSON", AP.as_doc(urllib.parse.quote('{"a": 1}')) == {"a": 1})

    with tempfile.TemporaryDirectory() as out:
        # ---- apply: dry run ----
        acct = FakeAccount()
        ap, lines = applier(acct, out)
        check("dry run exits 0", ap.run(apply=False) == 0)
        check("dry run makes no writes", not [c for c in acct.calls if c[2] in WRITES])
        check("dry run plan lists create, attach, remove", all(s in " ".join(lines) for s in ("create managed policy", "attach", "remove the pilot")))
        check("printed text never shows the account ID", ACCT not in " ".join(lines))

        # ---- apply: real ----
        ap, lines = applier(acct, out)
        check("apply exits 0", ap.run(apply=True) == 0, lines)
        arn = f"arn:aws:iam::{ACCT}:policy/ops-audit-access"
        check("managed policy created and attached", acct.attached == [arn])
        check("pilot inline policy removed", acct.inline == {})
        check("live default version equals the template", next(v for v in acct.managed[arn] if v["IsDefaultVersion"])["Document"] == doc)
        check("apply log saved", any(f.startswith("apply_policy_") for f in os.listdir(out)))
        check("apply printed text never shows the account ID", ACCT not in " ".join(lines))

        # ---- apply: idempotent ----
        n = len([c for c in acct.calls if c[2] in WRITES])
        ap, lines = applier(acct, out)
        check("second apply exits 0", ap.run(apply=True) == 0)
        check("second apply writes nothing", len([c for c in acct.calls if c[2] in WRITES]) == n)
        check("second apply says nothing to do", "nothing to do" in " ".join(lines))

        # ---- check: all pass on the correct policy ----
        ch, lines = checker(acct, out)
        rc = ch.run()
        check("policy check passes on the correct policy", rc == 0, failed_rows(ch))
        groups = {g: sum(1 for r in ch.rows if r["group"] == g) for g in ("allowed", "planted", "off-plan", "open", "behaviour")}
        check("41 allowed operations checked", groups["allowed"] == 41, groups)
        check("9 planted denials checked", groups["planted"] == 9, groups)
        check("10 off-plan denials checked", groups["off-plan"] == 10, groups)
        check("runner session name is a fresh UUID", len(acct.sessions) == 1)
        with open(os.path.join(out, "check_sessions.csv")) as fh:
            rows = list(csv.reader(fh))
        check("check session recorded for the parser", rows[-1][0] == acct.sessions[-1] and rows[-1][1] == "policy_check")
        check("check printed text never shows the account ID", ACCT not in " ".join(lines))
        check("runner made no write calls", not [c for c in acct.calls if c[0] == "role" and c[2] in WRITES])

        # ---- check catches broken states ----
        a2 = _applied()
        a2.managed[arn][-1]["Document"]["Statement"][0]["Action"].remove("s3:GetBucketVersioning")
        ch, _ = checker(a2, out)
        check("missing allowed action -> check fails", ch.run() == 2 and "s3:GetBucketVersioning" in failed_rows(ch), failed_rows(ch))

        a2 = _applied()
        st = next(s for s in a2.managed[arn][-1]["Document"]["Statement"] if s.get("Sid") == "DenySubscriptionFilterRead")
        st["Resource"] = [r.replace("jobs-03", "jobs-02") for r in st["Resource"]]
        ch, _ = checker(a2, out)
        check("denial on the wrong log group -> check fails", ch.run() == 2 and
              any("T3" in x for x in failed_rows(ch)), failed_rows(ch))

        a2 = _applied()
        a2.inline["open14-temp-test"] = PILOT_DOC
        ch, _ = checker(a2, out)
        check("leftover inline policy -> check fails", ch.run() == 2 and "role has no inline policy" in failed_rows(ch))

        a2 = _applied()
        a2.managed[arn][-1]["Document"]["Statement"][0]["Action"].append("ssm:GetParametersByPath")
        ch, _ = checker(a2, out)
        check("GetParametersByPath allowed by mistake -> check fails", ch.run() == 2 and
              "P5 GetParametersByPath stays off" in failed_rows(ch), failed_rows(ch))

        a2 = _applied()
        a2.managed[arn][-1]["Document"]["Statement"][0]["Action"] += ["iam:GetPolicy", "iam:GetPolicyVersion"]
        ch, _ = checker(a2, out)
        check("own policy readable -> OPEN-7 checks fail", ch.run() == 2 and
              "OPEN-7 own policy hidden: GetPolicyVersion" in failed_rows(ch), failed_rows(ch))

        a2 = _applied()
        a2.managed[arn][-1]["Document"]["Statement"] = [s for s in a2.managed[arn][-1]["Document"]["Statement"]
                                                        if s.get("Sid") != "DenyStackResourceList"]
        ch, _ = checker(a2, out)
        check("missing stack-core denial -> check fails", ch.run() == 2 and
              "T11/T12 ListStackResources on stack-core" in failed_rows(ch), failed_rows(ch))

        a2 = _applied()
        ch, _ = checker(a2, out, keys=keys_json(T2=["collegeproj-svc-ingest"]))
        check("answer keys disagree with the policy -> check fails", ch.run() == 2 and
              any("iam:GetRolePolicy" in x for x in failed_rows(ch)))

        a2 = _applied()
        ch, _ = checker(a2, out, keys=keys_json(mismatches=["T4: x"]))
        check("answer keys with spec mismatches -> check fails", ch.run() == 2)

        a2 = _applied()
        a2.groups[35], a2.groups[11] = a2.groups[11], a2.groups[35]   # both no-retention with a filter: only the position differs
        ch, _ = checker(a2, out)
        check("T3 group moved from position 36 -> check fails", ch.run() == 2 and
              any("position 36" in x for x in failed_rows(ch)), failed_rows(ch))

        def split_pair(d):
            st = next(s for s in d["Statement"] if s.get("Sid") == "DenyFunctionTagRead")
            st["Action"] = "lambda:ListTags"
            d["Statement"].append({"Sid": "DenyFunctionRead", "Effect": "Deny", "Action": "lambda:GetFunction",
                                   "Resource": st["Resource"] + ["arn:aws:lambda:us-west-2:{account_id}:function:collegeproj-fn-sync"]})
        tp = mutate_template(split_pair)
        a6 = FakeAccount()
        quiet(AP.Applier(SPEC, FakeSession(a6, "admin"), tp, tempfile.mkdtemp(), log=lambda m: None).run, True)
        ch, _ = checker(a6, out, template=tp)
        check("GetFunction and ListTags on different functions -> only the B29 pair check fails",
              ch.run() == 2 and failed_rows(ch) == ["T6 pair: GetFunction and ListTags denied on the same functions (B29)"], failed_rows(ch))

        ap, lines = applier(_applied(), out)
        ap.log(f"policy arn:aws:iam::{ACCT}:policy/x")
        check("apply log() masks the account ID", ACCT not in " ".join(lines) and "<account-id>" in " ".join(lines))
        ch, lines = checker(_applied(), out)
        ch.log(f"role arn:aws:iam::{ACCT}:role/x")
        check("check log() masks the account ID", ACCT not in " ".join(lines) and "<account-id>" in " ".join(lines))

        with tempfile.TemporaryDirectory() as empty:
            a2 = _applied()
            lines = []
            ch = PC.Checker(SPEC, FakeSession(a2, "admin"),
                            lambda: (FakeSession(a2, "role"), "00000000-0000-0000-0000-000000000000"),
                            empty, sleep=lambda s: None, log=lines.append)
            check("no answer keys -> check fails", ch.run() == 2 and "answer keys found" in failed_rows(ch))

        # ---- apply: template change, version limit, stops ----
        a3 = _applied()
        t2 = mutate_template(lambda d: d["Statement"][0]["Action"].__setitem__(0, "cloudformation:DescribeStacks") or None)
        ap, _ = applier(a3, out, t2)
        check("template with a duplicate action is refused", ap.run(apply=True) == 1)
        for i in range(4):
            a3.managed[arn].append({"VersionId": f"old{i}", "Document": doc, "IsDefaultVersion": False, "CreateDate": -10 + i})
        t3 = mutate_template(lambda d: d["Statement"][1].__setitem__("Sid", "DenyBucketPolicyReadV2"))
        ap, _ = applier(a3, out, t3)
        check("changed template -> new default version", ap.run(apply=True) == 0)
        check("5-version limit respected: oldest non-default deleted", "old0" not in [v["VersionId"] for v in a3.managed[arn]]
              and len(a3.managed[arn]) == 5)

        a4 = FakeAccount()
        a4.inline["open14-temp-test"] = PILOT_DOC
        ap, _ = applier(a4, out)
        check("unexpected inline policy -> stop, exit 1", ap.run(apply=True) == 1)
        check("stop made no writes", not [c for c in a4.calls if c[2] in WRITES])
        a5 = FakeAccount()
        a5.attached.append("arn:aws:iam::aws:policy/ReadOnlyAccess")
        ap, _ = applier(a5, out)
        check("unexpected attached policy -> stop, exit 1", ap.run(apply=True) == 1)

        # ---- runner_session refuses the wrong identity ----
        def wrong(profile_name=None, region_name=None, aws_access_key_id=None, **kw):
            return FakeSession(FakeAccount(), "admin")
        check("runner_session refuses non-runner credentials",
              _raises(lambda: PC.runner_session(SPEC, "runner", "arn", sleep=lambda s: None, session_cls=wrong), SystemExit))

        # ---- arn_name ----
        check("arn_name handles every resource form", [PC.arn_name(x) for x in (
            "arn:aws:s3:::b-1", f"arn:aws:iam::{ACCT}:role/r", f"arn:aws:logs:{REGION}:{ACCT}:log-group:/a/b:*",
            f"arn:aws:lambda:{REGION}:{ACCT}:function:f:*", f"arn:aws:ssm:{REGION}:{ACCT}:parameter/p/q",
            f"arn:aws:dynamodb:{REGION}:{ACCT}:table/t", f"arn:aws:cloudformation:{REGION}:{ACCT}:stack/s/*", "*")]
              == ["b-1", "r", "/a/b", "f", "/p/q", "t", "s", "*"])

    total = len(PASSED) + len(FAILED)
    print(f"{len(PASSED)}/{total} passed")
    return 0 if not FAILED else 1


def _applied():
    a = FakeAccount()
    quiet(AP.Applier(SPEC, FakeSession(a, "admin"), AP.TEMPLATE, tempfile.mkdtemp(), log=lambda m: None).run, True)
    return a


def _raises(fn, exc=Exception):
    try:
        fn()
    except exc:
        return True
    return False


_SERVICE_FOR = {"tag": "resourcegroupstaggingapi"}


def _real_action(action):
    """True if an IAM action maps to a real operation in botocore's models (with the known S3 renames)."""
    svc, name = action.split(":")
    renames = {"s3:ListAllMyBuckets": ("s3", "ListBuckets"), "s3:GetLifecycleConfiguration": ("s3", "GetBucketLifecycleConfiguration"),
               "s3:GetBucketPublicAccessBlock": ("s3", "GetPublicAccessBlock"),
               "s3:GetAccountPublicAccessBlock": ("s3control", "GetPublicAccessBlock")}
    svc, name = renames.get(action, (_SERVICE_FOR.get(svc, svc), name))
    if svc not in _CLIENTS:
        _CLIENTS[svc] = boto3.client(svc, region_name=REGION, aws_access_key_id="x", aws_secret_access_key="y")
    return name in _CLIENTS[svc].meta.service_model.operation_names


if __name__ == "__main__":
    sys.exit(main())
