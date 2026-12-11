#!/usr/bin/env python3
"""
Shared role assumption for every actor class (C4). The script runner, the agent harness and the human
wrapper all start their sessions through this module, so the AssumeRole event in CloudTrail looks the same
for every class (rule C28: same machine, same credential supply, same role-assumption mechanism).

  creds, session_name, account = assume(spec, profile="runner")
  env = child_env(creds, spec["region"])          # for a child process (script runner, human shell)
  sess = session(creds, spec["region"])           # for in-process use (agent harness)

Each call makes a fresh role session with a random UUID name (A8). The mapping from session name to
actor, task and run is kept outside the log by the caller.
"""
import os
import time
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

CFG = Config(retries={"mode": "standard", "max_attempts": 10})
DURATION_SECONDS = 3600
KEEP_AWS_VARS = ("AWS_CA_BUNDLE",)   # the only inherited AWS_* variable passed to a child process


def role_arn(spec, account):
    return f"arn:aws:iam::{account}:role/{spec['principals']['project_role']['name']}"


def assume(spec, profile="runner", sleep=time.sleep, session_cls=boto3.Session):
    """Assume the project role as the runner user. Returns (credentials, session_name, account)."""
    base = session_cls(profile_name=profile, region_name=spec["region"])
    sts = base.client("sts", config=CFG)
    ident = sts.get_caller_identity()
    if not ident["Arn"].endswith("user/" + spec["principals"]["runner_user"]["name"]):
        raise SystemExit("the runner profile is not the runner user; stopping")
    name = str(uuid.uuid4())
    for i in range(6):   # a freshly changed role can take a few seconds to accept AssumeRole
        try:
            c = sts.assume_role(RoleArn=role_arn(spec, ident["Account"]), RoleSessionName=name,
                                DurationSeconds=DURATION_SECONDS)["Credentials"]
            creds = {k: c[k] for k in ("AccessKeyId", "SecretAccessKey", "SessionToken")}
            return creds, name, ident["Account"]
        except ClientError:
            if i == 5:
                raise
            sleep(5)


def child_env(creds, region, base=None):
    """Environment for a child process: the role credentials and region only.
    Every other AWS_* variable is dropped, and the AWS config and credentials files are hidden, so the
    child can never fall back to the admin keys or to a profile's settings."""
    src = os.environ if base is None else base
    env = {k: v for k, v in src.items() if not k.startswith("AWS_") or k in KEEP_AWS_VARS}
    env.update({
        "AWS_ACCESS_KEY_ID": creds["AccessKeyId"],
        "AWS_SECRET_ACCESS_KEY": creds["SecretAccessKey"],
        "AWS_SESSION_TOKEN": creds["SessionToken"],
        "AWS_REGION": region,
        "AWS_DEFAULT_REGION": region,
        "AWS_CONFIG_FILE": os.devnull,
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
    })
    return env


def session(creds, region, session_cls=boto3.Session):
    """A boto3 session with the role credentials, for in-process use (agent harness)."""
    return session_cls(aws_access_key_id=creds["AccessKeyId"], aws_secret_access_key=creds["SecretAccessKey"],
                       aws_session_token=creds["SessionToken"], region_name=region)
