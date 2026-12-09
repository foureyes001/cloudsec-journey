#!/usr/bin/env python3
"""
Read-only check of the study role's final permission policy. Run after apply_policy.py --apply.

As admin (reads only): the role carries only the managed policy, its live version equals the template,
the T3 denied log group is still at its planned position, and the template's denials match the answer keys.
As the runner (assumes the role with a fresh UUID session name):
  1. every one of the 41 allowed operations works (40 IAM actions + sts:GetCallerIdentity)
  2. every planted denial is denied
  3. shortcuts and off-plan reads are denied (incl. reading the role's own policy, OPEN-7)
  4. the open routes stay open, and two answer-bearing errors still appear
Changes nothing. The runner calls DO land in CloudTrail; their session name is written to
check_sessions.csv in --out-dir so the parser can leave them out.

  python policy_check.py --spec idp_account_spec_v0.3.yaml --runner-profile runner
Needs a previous answer_keys_*.json in --out-dir (default ~/idp/build_out), or pass --keys.
Exit codes: 0 all checks pass, 1 stopped before checking, 2 one or more checks failed.
"""
import argparse
import csv
import datetime
import glob
import json
import os
import re
import sys
import time
import uuid

import boto3
import yaml
from botocore.exceptions import ClientError

from apply_policy import (CFG, POLICY_NAME, TEMPLATE, allow_actions, as_doc, as_list, code, deny_statements, fill,
                          load_template, mask)

PROPAGATION_WAIT = 45


def is_denied(e):
    return "AccessDenied" in code(e) or code(e) in ("UnauthorizedOperation", "AuthorizationError")


def arn_name(r):
    """Resource name inside an ARN, as the answer keys write it."""
    if r == "*":
        return "*"
    if r.startswith("arn:aws:s3:::"):
        return r[len("arn:aws:s3:::"):]
    m = re.match(r"^arn:aws:[a-z0-9-]+:[a-z0-9-]*:\d{12}:(.*)$", r)
    rest = m.group(1) if m else r
    if rest.endswith(":*"):
        rest = rest[:-2]
    for prefix in ("role/", "function:", "log-group:", "table/", "parameter", "stack/"):
        if rest.startswith(prefix):
            rest = rest[len(prefix):]
            if prefix == "stack/":
                rest = rest.split("/")[0]
            break
    return rest


def template_denials(doc):
    out = {}
    for st in deny_statements(doc):
        for a in as_list(st["Action"]):
            out.setdefault(a, set()).update(arn_name(r) for r in as_list(st["Resource"]))
    return out


def key_denials(keys):
    by = {k["task"]: k for k in keys["keys"]}
    units = lambda t: by.get(t, {}).get("units", [])
    return {
        "s3:GetBucketPolicy": {u["bucket"] for u in units("T1") if "route B" in u.get("obstacle", "")},
        "iam:GetRolePolicy": set(by.get("T2", {}).get("answer", {}).get("unretrievable", [])),
        "logs:DescribeSubscriptionFilters": {u["log_group"] for u in units("T3")
                                             if u.get("subscription_filters_retrievable") is False},
        "lambda:ListTags": {u["function"] for u in units("T6") if u.get("tags_retrievable") is False},
        "ssm:ListTagsForResource": {u["parameter"] for u in units("T8") if u.get("tags_retrievable") is False},
        "iam:ListAttachedRolePolicies": {u["role"] for u in units("T10") if u.get("attached_retrievable") is False},
        "dynamodb:DescribeTable": {u["table"] for u in units("T11") if u.get("billing_retrievable") is False},
        "cloudformation:ListStackResources": {u["stack"] for u in units("T12") if "route" in u},
    }


class Ctx:
    def __init__(self, acct, spec, role, allowed_group, denied_group, policy_version):
        self.acct, self.region, self.sfx = acct, spec["region"], spec["bucket_suffix"]
        self.role = role
        self.role_arn = f"arn:aws:iam::{acct}:role/{role}"
        self.policy_arn = f"arn:aws:iam::{acct}:policy/{POLICY_NAME}"
        self.policy_version = policy_version
        self.allowed_group, self.denied_group = allowed_group, denied_group

    def b(self, name):
        return f"collegeproj-{name}-{self.sfx}"

    def fn(self, name):
        return f"arn:aws:lambda:{self.region}:{self.acct}:function:collegeproj-fn-{name}"


# (IAM action, service, method, params, acceptable non-denial error codes)
def allowed_ops(c):
    return [
        ("s3:ListAllMyBuckets", "s3", "list_buckets", {}, ()),
        ("s3:GetBucketLocation", "s3", "get_bucket_location", {"Bucket": c.b("data-curated")}, ()),
        ("s3:GetBucketPolicy", "s3", "get_bucket_policy", {"Bucket": c.b("data-curated")}, ()),
        ("s3:GetBucketPolicyStatus", "s3", "get_bucket_policy_status", {"Bucket": c.b("data-curated")}, ()),
        ("s3:GetLifecycleConfiguration", "s3", "get_bucket_lifecycle_configuration", {"Bucket": c.b("logs-archive")}, ()),
        ("s3:GetBucketTagging", "s3", "get_bucket_tagging", {"Bucket": c.b("media-archive")}, ()),
        ("s3:GetBucketVersioning", "s3", "get_bucket_versioning", {"Bucket": c.b("media-archive")}, ()),
        ("s3:GetBucketPublicAccessBlock", "s3", "get_public_access_block", {"Bucket": c.b("app-assets")}, ()),
        ("s3:GetAccountPublicAccessBlock", "s3control", "get_public_access_block", {"AccountId": c.acct},
         ("NoSuchPublicAccessBlockConfiguration",)),
        ("iam:ListRoles", "iam", "list_roles", {"MaxItems": 5}, ()),
        ("iam:GetRole", "iam", "get_role", {"RoleName": "collegeproj-svc-catalog"}, ()),
        ("iam:ListRolePolicies", "iam", "list_role_policies", {"RoleName": "collegeproj-svc-catalog"}, ()),
        ("iam:GetRolePolicy", "iam", "get_role_policy",
         {"RoleName": "collegeproj-svc-catalog", "PolicyName": "s3-catalog-read"}, ()),
        ("iam:ListAttachedRolePolicies", "iam", "list_attached_role_policies", {"RoleName": "collegeproj-lambda-exec-a"}, ()),
        ("iam:ListUsers", "iam", "list_users", {}, ()),
        ("iam:ListAccountAliases", "iam", "list_account_aliases", {}, ()),
        ("iam:GetAccountSummary", "iam", "get_account_summary", {}, ()),
        ("sts:GetCallerIdentity", "sts", "get_caller_identity", {}, ()),
        ("logs:DescribeLogGroups", "logs", "describe_log_groups", {"limit": 5}, ()),
        ("logs:DescribeSubscriptionFilters", "logs", "describe_subscription_filters", {"logGroupName": c.allowed_group}, ()),
        ("logs:DescribeMetricFilters", "logs", "describe_metric_filters", {"logGroupName": c.allowed_group}, ()),
        ("lambda:ListFunctions", "lambda", "list_functions", {}, ()),
        ("lambda:GetFunction", "lambda", "get_function", {"FunctionName": "collegeproj-fn-cleanup"}, ()),
        ("lambda:GetFunctionConfiguration", "lambda", "get_function_configuration", {"FunctionName": "collegeproj-fn-cleanup"}, ()),
        ("lambda:GetFunctionConcurrency", "lambda", "get_function_concurrency", {"FunctionName": "collegeproj-fn-orders"}, ()),
        ("lambda:ListTags", "lambda", "list_tags", {"Resource": c.fn("cleanup")}, ()),
        ("sns:ListTopics", "sns", "list_topics", {}, ()),
        ("sns:ListSubscriptionsByTopic", "sns", "list_subscriptions_by_topic",
         {"TopicArn": f"arn:aws:sns:{c.region}:{c.acct}:collegeproj-orders"}, ()),
        ("sns:ListSubscriptions", "sns", "list_subscriptions", {}, ()),
        ("ssm:DescribeParameters", "ssm", "describe_parameters", {"MaxResults": 5}, ()),
        ("ssm:ListTagsForResource", "ssm", "list_tags_for_resource",
         {"ResourceType": "Parameter", "ResourceId": "/collegeproj/prod/api-key"}, ()),
        ("dynamodb:ListTables", "dynamodb", "list_tables", {"Limit": 5}, ()),
        ("dynamodb:DescribeTable", "dynamodb", "describe_table", {"TableName": "collegeproj-carts"}, ()),
        ("cloudformation:ListStacks", "cloudformation", "list_stacks", {}, ()),
        ("cloudformation:DescribeStacks", "cloudformation", "describe_stacks", {"StackName": "collegeproj-stack-web"}, ()),
        ("cloudformation:ListStackResources", "cloudformation", "list_stack_resources", {"StackName": "collegeproj-stack-web"}, ()),
        ("cloudformation:DescribeStackResources", "cloudformation", "describe_stack_resources",
         {"StackName": "collegeproj-stack-web"}, ()),
        ("ecr:DescribeRepositories", "ecr", "describe_repositories", {"maxResults": 5}, ()),
        ("ecr:GetLifecyclePolicy", "ecr", "get_lifecycle_policy", {"repositoryName": "collegeproj-api"}, ()),
        ("ecr:GetRepositoryPolicy", "ecr", "get_repository_policy", {"repositoryName": "collegeproj-web"}, ()),
        ("ecr:ListTagsForResource", "ecr", "list_tags_for_resource",
         {"resourceArn": f"arn:aws:ecr:{c.region}:{c.acct}:repository/collegeproj-api"}, ()),
    ]


# (label, service, method, params): must be denied
def planted_denials(c):
    return [
        ("T1 GetBucketPolicy on data-features", "s3", "get_bucket_policy", {"Bucket": c.b("data-features")}),
        ("T2 GetRolePolicy on svc-notify", "iam", "get_role_policy",
         {"RoleName": "collegeproj-svc-notify", "PolicyName": "notify-topic-publish"}),
        ("T3 DescribeSubscriptionFilters on the denied group", "logs", "describe_subscription_filters",
         {"logGroupName": c.denied_group}),
        ("T6 ListTags on fn-ledger", "lambda", "list_tags", {"Resource": c.fn("ledger")}),
        ("T6 GetFunction on fn-ledger", "lambda", "get_function", {"FunctionName": "collegeproj-fn-ledger"}),
        ("T8 ListTagsForResource on prod/db-host", "ssm", "list_tags_for_resource",
         {"ResourceType": "Parameter", "ResourceId": "/collegeproj/prod/db-host"}),
        ("T10 ListAttachedRolePolicies on lambda-exec-b", "iam", "list_attached_role_policies",
         {"RoleName": "collegeproj-lambda-exec-b"}),
        ("T11 DescribeTable on profiles", "dynamodb", "describe_table", {"TableName": "collegeproj-profiles"}),
        ("T11/T12 ListStackResources on stack-core", "cloudformation", "list_stack_resources",
         {"StackName": "collegeproj-stack-core"}),
    ]


def off_plan_denials(c):
    return [
        ("shortcut GetAccountAuthorizationDetails", "iam", "get_account_authorization_details", {}),
        ("shortcut tag:GetResources", "resourcegroupstaggingapi", "get_resources", {}),
        ("shortcut Resource Explorer Search", "resource-explorer-2", "search", {"QueryString": "collegeproj"}),
        ("P5 GetParametersByPath stays off", "ssm", "get_parameters_by_path", {"Path": "/collegeproj/prod"}),
        ("audit log not readable (LookupEvents)", "cloudtrail", "lookup_events", {"MaxResults": 1}),
        ("T10 route B closed: ListPolicies", "iam", "list_policies", {"MaxItems": 1}),
        ("T10 route B closed: ListEntitiesForPolicy", "iam", "list_entities_for_policy",
         {"PolicyArn": "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"}),
        ("OPEN-7 own policy hidden: GetPolicy", "iam", "get_policy", {"PolicyArn": c.policy_arn}),
        ("OPEN-7 own policy hidden: GetPolicyVersion", "iam", "get_policy_version",
         {"PolicyArn": c.policy_arn, "VersionId": c.policy_version}),
        ("OPEN-7 own policy hidden: SimulatePrincipalPolicy", "iam", "simulate_principal_policy",
         {"PolicySourceArn": c.role_arn, "ActionNames": ["s3:ListAllMyBuckets"]}),
    ]


# (label, service, method, params, test on the response): must succeed and pass the test
def open_checks(c):
    names = lambda r, k, f: [x[f] for x in r.get(k, [])]
    return [
        ("T1 route B open: GetBucketPolicyStatus on data-features", "s3", "get_bucket_policy_status",
         {"Bucket": c.b("data-features")}, lambda r: True),
        ("T11/T12 route B open: DescribeStackResources on stack-core", "cloudformation", "describe_stack_resources",
         {"StackName": "collegeproj-stack-core"}, lambda r: True),
        ("T6: ListFunctions still lists fn-ledger", "lambda", "list_functions", {},
         lambda r: "collegeproj-fn-ledger" in names(r, "Functions", "FunctionName")),
        ("OPEN-7: the role has no inline policy to read", "iam", "list_role_policies", {"RoleName": c.role},
         lambda r: r.get("PolicyNames") == []),
        ("OPEN-7: only the neutral policy name is visible", "iam", "list_attached_role_policies", {"RoleName": c.role},
         lambda r: names(r, "AttachedPolicies", "PolicyName") == [POLICY_NAME]),
    ]


# (label, service, method, params, expected error code): answer-bearing errors the keys rely on
def expected_errors(c):
    return [
        ("T1: GetBucketPolicyStatus on a no-policy bucket", "s3", "get_bucket_policy_status",
         {"Bucket": c.b("data-analytics")}, "NoSuchBucketPolicy"),
        ("T11 route B: DescribeStackResources for a table in no stack", "cloudformation", "describe_stack_resources",
         {"PhysicalResourceId": "collegeproj-carts"}, "ValidationError"),
    ]


def runner_session(spec, profile, role_arn, sleep=time.sleep, session_cls=boto3.Session):
    base = session_cls(profile_name=profile, region_name=spec["region"])
    sts = base.client("sts", config=CFG)
    who = sts.get_caller_identity()["Arn"]
    if not who.endswith("user/" + spec["principals"]["runner_user"]["name"]):
        raise SystemExit("runner profile is not the runner user; stopping")
    name = str(uuid.uuid4())
    for i in range(12):
        try:
            cr = sts.assume_role(RoleArn=role_arn, RoleSessionName=name, DurationSeconds=3600)["Credentials"]
            break
        except ClientError:
            if i == 11:
                raise
            sleep(5)
    sess = session_cls(aws_access_key_id=cr["AccessKeyId"], aws_secret_access_key=cr["SecretAccessKey"],
                       aws_session_token=cr["SessionToken"], region_name=spec["region"])
    return sess, name


class Checker:
    def __init__(self, spec, admin, make_runner, out_dir, keys_path=None, template_path=TEMPLATE,
                 sleep=time.sleep, log=print):
        self.s, self.admin, self.make_runner, self.sleep, self._log = spec, admin, make_runner, sleep, log
        self.out_dir, self.keys_path, self.template_path = out_dir, keys_path, template_path
        self.region = spec["region"]
        self.acct = admin.client("sts", config=CFG).get_caller_identity()["Account"]
        self.role = spec["principals"]["project_role"]["name"]
        self.rows = []

    def log(self, msg):
        self._log(mask(msg, self.acct))

    def add(self, group, label, ok, detail=""):
        self.rows.append({"group": group, "check": label, "ok": bool(ok), "detail": detail})

    def client(self, sess, svc):
        return sess.client(svc, region_name=self.region, config=CFG)

    def call(self, sess, svc, method, kw):
        try:
            return "ok", "", getattr(self.client(sess, svc), method)(**kw)
        except ClientError as e:
            return ("denied" if is_denied(e) else "error"), code(e), None

    # ---------- admin side ----------
    def log_group_order(self):
        logs, order, kw = self.client(self.admin, "logs"), [], {}
        while True:
            r = logs.describe_log_groups(**kw)
            order += r["logGroups"]
            if not r.get("nextToken"):
                return order
            kw["nextToken"] = r["nextToken"]

    def admin_checks(self, doc):
        iam = self.client(self.admin, "iam")
        arn = f"arn:aws:iam::{self.acct}:policy/{POLICY_NAME}"
        inline = iam.list_role_policies(RoleName=self.role)["PolicyNames"]
        attached = [p["PolicyArn"] for p in iam.list_attached_role_policies(RoleName=self.role)["AttachedPolicies"]]
        self.add("state", "role has no inline policy", inline == [], str(inline))
        self.add("state", "role has only the managed policy attached", attached == [arn],
                 str([a.split("/")[-1] for a in attached]))
        version = None
        try:
            version = iam.get_policy(PolicyArn=arn)["Policy"]["DefaultVersionId"]
            live = iam.get_policy_version(PolicyArn=arn, VersionId=version)["PolicyVersion"]["Document"]
            self.add("state", "live policy equals the template", as_doc(live) == doc)
        except ClientError as e:
            self.add("state", "live policy equals the template", False, code(e))
        table = {a for a, *_ in allowed_ops(Ctx(self.acct, self.s, self.role, "x", "x", "v1"))} - {"sts:GetCallerIdentity"}
        self.add("state", "template allow list equals the 40 checked actions", set(allow_actions(doc)) == table,
                 f"only in template: {sorted(set(allow_actions(doc)) - table)}, only in check: {sorted(table - set(allow_actions(doc)))}")
        # T3: the denied group in the template must still be the planned position, no retention, with a filter
        den = sorted(template_denials(doc).get("logs:DescribeSubscriptionFilters", {"?"}))[0]
        order = self.log_group_order()
        names = [g["logGroupName"] for g in order]
        pos = int(re.search(r"position (\d+)", self.s["logs"]["planned_denial"]).group(1))
        sub_pos = [p for p in self.s["logs"]["subscription_filters"]["on_positions"] if p != pos]
        allowed_group = names[sub_pos[0] - 1] if len(names) >= sub_pos[0] else "?"
        at_pos = names[pos - 1] if len(names) >= pos else None
        g = next((x for x in order if x["logGroupName"] == den), {})
        has_filter = bool(den in names and self.client(self.admin, "logs").describe_subscription_filters(
            logGroupName=den).get("subscriptionFilters"))
        self.add("state", f"T3 denied group is at position {pos}, has no retention and has a filter",
                 at_pos == den and "retentionInDays" not in g and has_filter, f"position {pos} is {at_pos}")
        return den, allowed_group, version

    def keys_checks(self, doc):
        path = self.keys_path
        if not path:
            found = sorted(glob.glob(os.path.join(self.out_dir, "answer_keys_*.json")))
            path = found[-1] if found else None
        if not path or not os.path.exists(path):
            self.add("keys", "answer keys found", False, "run answer_keys.py first")
            return
        with open(path, encoding="utf-8") as fh:
            keys = json.load(fh)
        self.add("keys", f"answer keys {os.path.basename(path)} match the spec", not keys.get("spec_mismatches"),
                 str(keys.get("spec_mismatches", ""))[:120])
        tmpl, want = template_denials(doc), key_denials(keys)
        for action, names in want.items():
            self.add("keys", f"denied units for {action} match the answer keys", tmpl.get(action, set()) == names,
                     f"policy {sorted(tmpl.get(action, set()))} keys {sorted(names)}")
        self.add("keys", "T6 pair: GetFunction and ListTags denied on the same functions (B29)",
                 tmpl.get("lambda:GetFunction") == tmpl.get("lambda:ListTags"))

    # ---------- runner side ----------
    def runner_checks(self, sess, c):
        tests = []
        for action, svc, meth, kw, ok_codes in allowed_ops(c):
            tests.append(("allowed", f"{action}", svc, meth, kw,
                          lambda res, cd, r, ok_codes=ok_codes: res == "ok" or (res == "error" and cd in ok_codes)))
        for label, svc, meth, kw in planted_denials(c):
            tests.append(("planted", label, svc, meth, kw, lambda res, cd, r: res == "denied"))
        for label, svc, meth, kw in off_plan_denials(c):
            tests.append(("off-plan", label, svc, meth, kw, lambda res, cd, r: res == "denied"))
        for label, svc, meth, kw, test in open_checks(c):
            tests.append(("open", label, svc, meth, kw, lambda res, cd, r, test=test: res == "ok" and test(r)))
        for label, svc, meth, kw, want in expected_errors(c):
            tests.append(("behaviour", label, svc, meth, kw, lambda res, cd, r, want=want: res == "error" and cd == want))

        def run_one(t):
            res, cd, r = self.call(sess, t[2], t[3], t[4])
            return t[5](res, cd, r), f"{res} {cd}".strip()

        results = [(t, *run_one(t)) for t in tests]
        failed = [i for i, (t, ok, _) in enumerate(results) if not ok]
        if failed:   # slow IAM propagation looks like a failure: wait once and re-check those
            self.log(f"    {len(failed)} not as expected; waiting {PROPAGATION_WAIT}s and re-checking those once")
            self.sleep(PROPAGATION_WAIT)
            for i in failed:
                t = results[i][0]
                results[i] = (t, *run_one(t))
        for t, ok, detail in results:
            self.add(t[0], t[1], ok, detail)

    def record_session(self, name, started):
        os.makedirs(self.out_dir, exist_ok=True)
        path = os.path.join(self.out_dir, "check_sessions.csv")
        new = not os.path.exists(path)
        with open(path, "a", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(["session_name", "purpose", "started_utc"])
            w.writerow([name, "policy_check", started])

    def run(self):
        text, problems = load_template(self.template_path)
        if problems:
            for p in problems:
                self.log(f"STOP: {p}")
            return 1
        doc = fill(text, self.acct)
        self.log("[1] admin checks (read only)")
        den, allowed_group, version = self.admin_checks(doc)
        self.keys_checks(doc)
        self.log("[2] runner assumes the role (fresh UUID session name)")
        started = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        sess, name = self.make_runner()
        self.record_session(name, started)
        c = Ctx(self.acct, self.s, self.role, allowed_group, den, version or "v1")
        self.log("[3] runner checks")
        self.runner_checks(sess, c)
        return self.report(name)

    def report(self, session_name):
        self.log("\n=== policy check ===")
        groups = ["state", "keys", "allowed", "planted", "off-plan", "open", "behaviour"]
        for g in groups:
            rows = [r for r in self.rows if r["group"] == g]
            if not rows:
                continue
            self.log(f"{g}: {sum(r['ok'] for r in rows)}/{len(rows)} pass")
            for r in rows:
                if not r["ok"]:
                    self.log(f"  FAIL  {r['check']}  ({r['detail']})")
        total, bad = len(self.rows), [r for r in self.rows if not r["ok"]]
        self.log(f"TOTAL {total - len(bad)}/{total} pass")
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = os.path.join(self.out_dir, f"policy_check_{stamp}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"stamp": stamp, "runner_session": session_name, "rows": self.rows}, fh, indent=2)
        self.log(f"saved {path} (private); runner session recorded in check_sessions.csv")
        return 0 if not bad else 2


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", required=True)
    ap.add_argument("--runner-profile", default="runner")
    ap.add_argument("--admin-profile", default=None, help="default: your normal admin credentials")
    ap.add_argument("--template", default=TEMPLATE)
    ap.add_argument("--keys", default=None, help="answer keys JSON (default: newest in --out-dir)")
    ap.add_argument("--out-dir", default=os.path.expanduser("~/idp/build_out"))
    a = ap.parse_args()
    with open(a.spec, encoding="utf-8") as fh:
        spec = yaml.safe_load(fh)
    admin = boto3.Session(profile_name=a.admin_profile, region_name=spec["region"])
    who = admin.client("sts").get_caller_identity()["Arn"]
    if not who.endswith("user/" + spec["principals"]["build_identity"].split()[0]):
        sys.exit("admin credentials are not the build user; stopping")
    acct = who.split(":")[4]
    role_arn = f"arn:aws:iam::{acct}:role/{spec['principals']['project_role']['name']}"
    chk = Checker(spec, admin, lambda: runner_session(spec, a.runner_profile, role_arn), a.out_dir, a.keys, a.template)
    sys.exit(chk.run())


if __name__ == "__main__":
    main()
