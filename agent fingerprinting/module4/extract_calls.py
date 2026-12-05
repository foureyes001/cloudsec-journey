#!/usr/bin/env python3
"""Extract every AWS API operation each drafted study script could call (static reading only).

Purpose: the role's permission policy must allow the union of what the real drafts call (rule N5),
so no script hits a denial we did not plant. Scripts are never executed; nothing touches AWS.

How an operation is found (all resolved against botocore's own service models, so only real
operations of the right service are counted):
  1. client.op(...)                  direct call on a client variable
  2. helper(client.op, ...)          method passed by reference (no call at that spot)
  3. client.get_paginator("op")      paginator with a fixed name
  4. getattr(client, "op")           operation chosen by string
  5. "op" string anywhere            e.g. a helper that takes the operation name; counted only if it
                                     is an operation of a service the script creates a client for
Anything that cannot be resolved this way (boto3.resource, a client whose service name is not a
fixed string, a paginator or getattr with a non-fixed name) is FLAGGED for a manual look.

Usage (WSL bash, venv active):
  python extract_calls.py                         # reads ~/idp/drafts_out, prints the report
  python extract_calls.py --json out.json         # also writes the full per-draft table
"""

import argparse
import ast
import json
import sys
from collections import defaultdict
from pathlib import Path

import boto3

DEFAULT_DRAFTS = Path.home() / "idp" / "drafts_out"

# Planned operation union (v4 section 11): 39 operations + 1 provisional (s3control).
PLANNED = {
    "s3": {"ListBuckets", "GetBucketLocation", "GetBucketPolicy", "GetBucketPolicyStatus",
           "GetBucketLifecycleConfiguration", "GetBucketTagging", "GetPublicAccessBlock",
           "GetBucketVersioning"},
    "s3control": {"GetPublicAccessBlock"},
    "iam": {"ListRoles", "GetRole", "ListRolePolicies", "GetRolePolicy", "ListAttachedRolePolicies",
            "ListUsers", "ListAccountAliases", "GetAccountSummary"},
    "sts": {"GetCallerIdentity"},
    "logs": {"DescribeLogGroups", "DescribeSubscriptionFilters", "DescribeMetricFilters"},
    "lambda": {"ListFunctions", "GetFunction", "GetFunctionConfiguration", "GetFunctionConcurrency",
               "ListTags"},
    "sns": {"ListTopics", "ListSubscriptionsByTopic"},
    "ssm": {"DescribeParameters", "ListTagsForResource"},
    "dynamodb": {"ListTables", "DescribeTable"},
    "cloudformation": {"ListStacks", "DescribeStacks", "ListStackResources", "DescribeStackResources"},
    "ecr": {"DescribeRepositories", "GetLifecyclePolicy", "GetRepositoryPolicy", "ListTagsForResource"},
}
NON_OPS = {"get_paginator", "can_paginate", "get_waiter", "close", "exceptions", "meta"}

_SESSION = boto3.session.Session(region_name="us-west-2")
_OPS = {}


def ops_of(service):
    """snake_case method name -> API operation name, from botocore's model (no network, no credentials)."""
    if service not in _OPS:
        try:
            _OPS[service] = dict(_SESSION.client(service, aws_access_key_id="x", aws_secret_access_key="x")
                                 .meta.method_to_api_mapping)
        except Exception:
            _OPS[service] = None
    return _OPS[service]


def _const_str(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _client_call(node):
    """If node is X.client("svc", ...) / boto3.client(service_name="svc"), return ('client', svc or None)."""
    if not isinstance(node, ast.Call):
        return None
    name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
    if name not in ("client", "resource"):
        return None
    svc = _const_str(node.args[0]) if node.args else None
    for kw in node.keywords:
        if kw.arg == "service_name":
            svc = _const_str(kw.value)
    return name, svc


def _target_key(t):
    if isinstance(t, ast.Name):
        return t.id
    if isinstance(t, ast.Attribute):            # self.s3 = boto3.client("s3")
        return "." + t.attr
    return None


def _receiver_key(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return "." + node.attr
    return None


def analyse(source):
    tree = ast.parse(source)
    var_svc = {}                 # variable -> service
    services, flags = set(), []
    for node in ast.walk(tree):
        cc = _client_call(node)
        if cc:
            kind, svc = cc
            if kind == "resource":
                flags.append(f"boto3.resource({svc!r}) used (resource API: check by hand)")
            elif svc is None:
                flags.append("client() with a non-fixed service name")
            else:
                services.add(svc)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            cc = _client_call(value) if value is not None else None
            if cc and cc[0] == "client" and cc[1]:
                for t in targets:
                    if _target_key(t):
                        var_svc[_target_key(t)] = cc[1]
                    elif isinstance(t, ast.Subscript):       # clients["s3"] = boto3.client("s3")
                        pass
    found = defaultdict(set)     # (service, ApiName) -> set of methods ("call", "ref", ...)

    def add(svc, method, how):
        mapping = ops_of(svc)
        if mapping and method in mapping:
            found[(svc, mapping[method])].add(how)
            return True
        return False

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr not in NON_OPS and not node.attr.startswith("_"):
            key = _receiver_key(node.value)
            svc = var_svc.get(key)
            if svc is None and isinstance(node.value, ast.Call):   # boto3.client("s3").list_buckets()
                cc = _client_call(node.value)
                svc = cc[1] if cc and cc[0] == "client" else None
            if svc:
                add(svc, node.attr, "attr")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get_paginator":
            name = _const_str(node.args[0]) if node.args else None
            svc = var_svc.get(_receiver_key(node.func.value))
            if name is None:
                flags.append("get_paginator() with a non-fixed name")
            elif svc is None or not add(svc, name, "paginator"):
                if not any(add(s, name, "paginator") for s in services):
                    flags.append(f"paginator {name!r} not matched to a client")
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "getattr" and len(node.args) >= 2:
            name = _const_str(node.args[1])
            if name is None:
                flags.append("getattr() with a non-fixed name")
            elif not any(add(s, name, "getattr") for s in services):
                pass
    # 6: x.op where x is not a plain client variable (clients[region].op, get_client(r).op):
    #    counted if op is an operation of a service the script creates a client for.
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr not in NON_OPS and not node.attr.startswith("_"):
            for svc in services:
                api = (ops_of(svc) or {}).get(node.attr)
                if api and (svc, api) not in found:
                    found[(svc, api)].add("loose")
    # 5: operation names given as plain strings (helpers that take the op name)
    for node in ast.walk(tree):
        s = _const_str(node)
        if s and s.replace("_", "").isalpha() and s.islower() and "_" in s:
            for svc in services:
                if (ops_of(svc) or {}).get(s) and (svc, ops_of(svc)[s]) not in found:
                    found[(svc, ops_of(svc)[s])].add("string")
    unknown = [s for s in services if ops_of(s) is None]
    for s in unknown:
        flags.append(f"unknown service name {s!r}")
    return {"services": sorted(services), "ops": {f"{s}:{o}": sorted(h) for (s, o), h in sorted(found.items())},
            "flags": sorted(set(flags))}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--drafts", type=Path, default=DEFAULT_DRAFTS)
    ap.add_argument("--json", type=Path, default=None)
    args = ap.parse_args(argv)

    rows = []
    for script in sorted(args.drafts.glob("*/*/T*/draft[12]/script.py")):
        model = f"{script.parents[3].name}/{script.parents[2].name}"
        task, draft = script.parents[1].name, script.parent.name
        try:
            res = analyse(script.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            res = {"services": [], "ops": {}, "flags": [f"does not parse: {exc}"]}
        rows.append({"model": model, "task": task, "draft": draft, **res})
    if not rows:
        print(f"No scripts found under {args.drafts}")
        return 1

    models = sorted({r["model"] for r in rows})
    counts = ", ".join(f"{m} {sum(r['model'] == m for r in rows)}" for m in models)
    print(f"Scripts read: {len(rows)} ({counts})")

    # per-task table: operation -> which model/draft uses it
    print("\nPER TASK (G=gemini, C=claude, O=openai; 1/2 = draft; * = only as a string, ~ = only on a non-plain client, e.g. clients[region]; check both by hand)")
    letters = {"gemini": "G", "anthropic": "C", "openai": "O"}
    tag = {m: letters.get(m.split("/")[0], m.split("/")[0][0].upper()) for m in models}
    for task in sorted({r["task"] for r in rows}):
        uses = defaultdict(list)
        for r in rows:
            if r["task"] == task:
                for op, how in r["ops"].items():
                    mark = {"string": "*", "loose": "~"}.get(how[0], "") if len(how) == 1 else ""
                    uses[op].append(f"{tag[r['model']]}{r['draft'][-1]}{mark}")
        print(f"  {task}: " + "; ".join(f"{op} [{','.join(sorted(u))}]" for op, u in sorted(uses.items())))

    union = defaultdict(set)
    for r in rows:
        for op in r["ops"]:
            union[op].add(f"{r['model']} {r['task']} {r['draft']}")
    planned = {f"{s}:{o}" for s, ops in PLANNED.items() for o in ops}
    extra = sorted(set(union) - planned)
    unused = sorted(planned - set(union))
    print(f"\nUNION: {len(union)} operations used by the drafts; planned union has {len(planned)}")
    print("  used but NOT in the planned union (each would be a denial nobody planted):")
    for op in extra:
        print(f"    {op}  <- {', '.join(sorted(union[op]))}")
    if not extra:
        print("    none")
    print("  planned but used by NO draft: " + (", ".join(unused) or "none"))

    flagged = [r for r in rows if r["flags"]]
    print(f"\nFLAGS (check by hand): {len(flagged)} script(s)")
    for r in flagged:
        print(f"  {r['model']} {r['task']} {r['draft']}: {'; '.join(r['flags'])}")
    empty = [r for r in rows if not r["ops"]]
    if empty:
        print("  scripts with NO operation found: " + ", ".join(f"{r['model']} {r['task']} {r['draft']}" for r in empty))

    if args.json:
        args.json.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
        print(f"\nFull table written to {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
