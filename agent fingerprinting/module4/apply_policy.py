#!/usr/bin/env python3
"""
Apply the final permission policy of the study role (Phase 0 step 5).

The policy is a customer-managed policy (OPEN-7, option c). Actors can see its name with
ListAttachedRolePolicies, but cannot read its contents: iam:GetPolicy and iam:GetPolicyVersion are not
allowed, so the planted denials stay hidden. The old pilot inline policy is removed.

Run as the build (admin) user, WSL, venv active, module4 folder:
  python apply_policy.py --spec idp_account_spec_v0.3.yaml            # dry run: checks and plan, changes nothing
  python apply_policy.py --spec idp_account_spec_v0.3.yaml --apply    # create or update, attach, remove pilot policy

The template has no account ID; it is filled in at run time from STS.
Log: --out-dir (default ~/idp/build_out), apply_policy_<stamp>.json (contains the account ID: private).
Exit codes: 0 done (or clean dry run), 1 stopped before any change, 2 changed but the final state is wrong.
"""
import argparse
import datetime
import json
import os
import re
import sys
import urllib.parse

import boto3
import yaml
from botocore.config import Config
from botocore.exceptions import ClientError

CFG = Config(retries={"mode": "standard", "max_attempts": 10})
POLICY_NAME = "ops-audit-access"
POLICY_DESCRIPTION = "Read-only access for operations audits"
PILOT_INLINE = "ops-audit-access"
TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ops_audit_policy_v1.json")
PLACEHOLDER = "{account_id}"
EXPECTED_ALLOW_ACTIONS = 40
MANAGED_POLICY_LIMIT = 6144   # characters, white space not counted (IAM quotas page, checked 7 Dec 2026)
ACTION_RE = re.compile(r"^[a-z0-9-]+:[A-Za-z0-9]+$")
FORBIDDEN_KEYS = ("NotAction", "NotResource", "Principal", "NotPrincipal", "Condition")


def code(e):
    return e.response.get("Error", {}).get("Code", "")


def as_doc(d):
    if isinstance(d, str):
        return json.loads(urllib.parse.unquote(d))
    return d


def as_list(x):
    return x if isinstance(x, list) else [x]


def mask(text, acct):
    return text.replace(acct, "<account-id>") if acct else text


def load_template(path):
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    problems = []
    if PLACEHOLDER not in text:
        problems.append("template has no {account_id} placeholder")
    if re.search(r"\d{12}", text):
        problems.append("template contains a 12-digit number (an account ID must never be committed)")
    try:
        json.loads(text)
    except ValueError as e:
        problems.append(f"template is not valid JSON: {e}")
    return text, problems


def fill(text, acct):
    if not re.fullmatch(r"\d{12}", acct or ""):
        raise ValueError("account ID must be 12 digits")
    return json.loads(text.replace(PLACEHOLDER, acct))


def policy_size(doc):
    return len(re.sub(r"\s", "", json.dumps(doc)))


def allow_actions(doc):
    return [a for st in doc.get("Statement", []) if st.get("Effect") == "Allow" for a in as_list(st.get("Action", []))]


def deny_statements(doc):
    return [st for st in doc.get("Statement", []) if st.get("Effect") == "Deny"]


def validate(doc):
    errs = []
    if doc.get("Version") != "2012-10-17":
        errs.append("Version must be 2012-10-17")
    stmts = doc.get("Statement", [])
    allows = [s for s in stmts if s.get("Effect") == "Allow"]
    if len(allows) != 1:
        errs.append(f"expected exactly 1 Allow statement, found {len(allows)}")
    for s in stmts:
        sid = s.get("Sid", "?")
        if s.get("Effect") not in ("Allow", "Deny"):
            errs.append(f"{sid}: Effect must be Allow or Deny")
        for k in FORBIDDEN_KEYS:
            if k in s:
                errs.append(f"{sid}: {k} is not allowed (no conditions, e.g. no region conditions, F26)")
        if "Action" not in s or "Resource" not in s:
            errs.append(f"{sid}: needs Action and Resource")
        for a in as_list(s.get("Action", [])):
            if not ACTION_RE.match(str(a)):
                errs.append(f"{sid}: action {a!r} is not a plain service:Name (no wildcards)")
        if s.get("Effect") == "Deny" and not s.get("Sid"):
            errs.append("every Deny statement needs a Sid")
    if allows:
        acts = as_list(allows[0].get("Action", []))
        if len(acts) != len(set(acts)):
            errs.append("duplicate actions in the Allow statement")
        if len(set(acts)) != EXPECTED_ALLOW_ACTIONS:
            errs.append(f"Allow statement has {len(set(acts))} actions, expected {EXPECTED_ALLOW_ACTIONS}")
        if allows[0].get("Resource") != "*":
            errs.append("the Allow statement must use Resource '*'")
    size = policy_size(doc)
    if size > MANAGED_POLICY_LIMIT:
        errs.append(f"policy is {size} characters, over the managed-policy limit of {MANAGED_POLICY_LIMIT}")
    return errs


class Applier:
    def __init__(self, spec, admin, template_path=TEMPLATE, out_dir=None, log=print):
        self.s, self.admin, self._log = spec, admin, log
        self.template_path = template_path
        self.out_dir = out_dir or os.path.expanduser("~/idp/build_out")
        self.iam = admin.client("iam", config=CFG)
        self.acct = admin.client("sts", config=CFG).get_caller_identity()["Account"]
        self.role = spec["principals"]["project_role"]["name"]
        self.arn = f"arn:aws:iam::{self.acct}:policy/{POLICY_NAME}"
        self.done = []

    def log(self, msg):
        self._log(mask(msg, self.acct))

    def current(self):
        inline = self.iam.list_role_policies(RoleName=self.role)["PolicyNames"]
        attached = [p["PolicyArn"] for p in self.iam.list_attached_role_policies(RoleName=self.role)["AttachedPolicies"]]
        try:
            pol = self.iam.get_policy(PolicyArn=self.arn)["Policy"]
            ver = self.iam.get_policy_version(PolicyArn=self.arn, VersionId=pol["DefaultVersionId"])["PolicyVersion"]
            live = as_doc(ver["Document"])
        except ClientError as e:
            if code(e) != "NoSuchEntity":
                raise
            pol, live = None, None
        return inline, attached, pol, live

    def new_version(self, doc):
        versions = self.iam.list_policy_versions(PolicyArn=self.arn)["Versions"]
        if len(versions) >= 5:   # IAM keeps at most 5 versions
            oldest = sorted((v for v in versions if not v["IsDefaultVersion"]), key=lambda v: v["CreateDate"])[0]
            self.iam.delete_policy_version(PolicyArn=self.arn, VersionId=oldest["VersionId"])
            self.done.append(f"deleted old policy version {oldest['VersionId']}")
        v = self.iam.create_policy_version(PolicyArn=self.arn, PolicyDocument=json.dumps(doc), SetAsDefault=True)
        self.done.append(f"created policy version {v['PolicyVersion']['VersionId']} (default)")

    def run(self, apply):
        text, problems = load_template(self.template_path)
        for p in problems:
            self.log(f"STOP: {p}")
        if problems:
            return 1
        doc = fill(text, self.acct)
        errs = validate(doc)
        self.log(f"[1] template {os.path.basename(self.template_path)}: {len(set(allow_actions(doc)))} allowed actions, "
                 f"{len(deny_statements(doc))} deny statements, size {policy_size(doc)} of {MANAGED_POLICY_LIMIT}")
        for e in errs:
            self.log(f"STOP: {e}")
        if errs:
            return 1
        inline, attached, pol, live = self.current()
        self.log(f"[2] role {self.role}: inline {inline}, attached {[a.split('/')[-1] for a in attached]}")
        stray_inline = [n for n in inline if n != PILOT_INLINE]
        stray_attached = [a for a in attached if a != self.arn]
        if stray_inline or stray_attached:
            self.log(f"STOP: unexpected policies on the role (inline {stray_inline}, attached {stray_attached}); "
                     "nothing changed. Find out where they came from first.")
            return 1
        plan = []
        if pol is None:
            plan.append(f"create managed policy {POLICY_NAME}")
        elif live != doc:
            plan.append(f"add a new default version of {POLICY_NAME} (template changed)")
        if self.arn not in attached:
            plan.append(f"attach {POLICY_NAME} to {self.role}")
        if PILOT_INLINE in inline:
            plan.append(f"remove the pilot inline policy {PILOT_INLINE}")
        self.log("[3] plan: " + ("; ".join(plan) if plan else "nothing to do, already applied"))
        if not apply:
            self.log("dry run: no changes made (add --apply to make them)")
            return 0
        if pol is None:
            self.iam.create_policy(PolicyName=POLICY_NAME, Path="/", PolicyDocument=json.dumps(doc),
                                   Description=POLICY_DESCRIPTION)
            self.done.append(f"created managed policy {POLICY_NAME}")
        elif live != doc:
            self.new_version(doc)
        if self.arn not in attached:
            self.iam.attach_role_policy(RoleName=self.role, PolicyArn=self.arn)
            self.done.append(f"attached {POLICY_NAME}")
        if PILOT_INLINE in inline:
            self.iam.delete_role_policy(RoleName=self.role, PolicyName=PILOT_INLINE)
            self.done.append(f"removed inline {PILOT_INLINE}")
        inline2, attached2, _, live2 = self.current()
        checks = {"no inline policies": inline2 == [], "only the managed policy attached": attached2 == [self.arn],
                  "live default version equals the template": live2 == doc}
        self.log("[4] done: " + ("; ".join(self.done) if self.done else "nothing"))
        for name, ok in checks.items():
            self.log(f"    {'OK  ' if ok else 'FAIL'} {name}")
        self.save(plan, checks)
        if all(checks.values()):
            if self.done:
                self.log("wait about 30 seconds (IAM propagation), then run policy_check.py")
            return 0
        return 2

    def save(self, plan, checks):
        os.makedirs(self.out_dir, exist_ok=True)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = os.path.join(self.out_dir, f"apply_policy_{stamp}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"stamp": stamp, "policy_arn": self.arn, "plan": plan, "done": self.done, "checks": checks}, fh, indent=2)
        self.log(f"saved {path} (private)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", required=True)
    ap.add_argument("--template", default=TEMPLATE)
    ap.add_argument("--admin-profile", default=None, help="default: your normal admin credentials")
    ap.add_argument("--out-dir", default=os.path.expanduser("~/idp/build_out"))
    ap.add_argument("--apply", action="store_true", help="make the changes (default: dry run)")
    a = ap.parse_args()
    with open(a.spec, encoding="utf-8") as fh:
        spec = yaml.safe_load(fh)
    admin = boto3.Session(profile_name=a.admin_profile, region_name=spec["region"])
    who = admin.client("sts").get_caller_identity()["Arn"]
    if not who.endswith("user/" + spec["principals"]["build_identity"].split()[0]):
        sys.exit("credentials are not the build (admin) user; stopping")
    sys.exit(Applier(spec, admin, a.template, a.out_dir).run(a.apply))


if __name__ == "__main__":
    main()
