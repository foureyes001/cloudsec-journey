#!/usr/bin/env python3
"""
Offline test for run_agents.py. No network, no AWS account, no model API.
Fake model APIs (one per provider, answering in each API's own reply format) and a fake `aws` program
(a small script that reports what it received) drive the whole agent loop.

  python test_run_agents_offline.py      # prints N/N passed
"""
import copy
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import draft_scripts as DS  # noqa: E402
import parse_trail as P  # noqa: E402
import run_agents as A  # noqa: E402

SPEC = {"region": "us-west-2", "bucket_suffix": "u7w2",
        "principals": {"runner_user": {"name": "ops-audit-runner"}, "project_role": {"name": "ops-audit-role"}}}
PASSED, FAILED = [], []


def check(name, cond, detail=""):
    (PASSED if cond else FAILED).append(name)
    if not cond:
        print(f"FAIL {name} {detail}")


FAKE_AWS = r'''#!/usr/bin/env python3
import json, os, sys, time
a = sys.argv[1:]
if a == ["--version"]:
    print("aws-cli/2.37.10 Python/3.14.6 Linux/6.6 exe/x86_64"); sys.exit(0)
if a[:1] == ["envcheck"]:
    print(json.dumps({"secret": os.environ.get("AWS_SECRET_ACCESS_KEY"), "region": os.environ.get("AWS_REGION"),
                      "pager": os.environ.get("AWS_PAGER"), "cfg": os.environ.get("AWS_CONFIG_FILE"),
                      "creds": os.environ.get("AWS_SHARED_CREDENTIALS_FILE"), "profile": os.environ.get("AWS_PROFILE"),
                      "stdin_tty": sys.stdin.isatty(), "stdin_data": sys.stdin.read(), "argv": a}))
    sys.exit(0)
if a[:1] == ["badsyntax"]:
    sys.stderr.write("aws: error: argument operation: Invalid choice\n"); sys.exit(252)
if a[:1] == ["denied"]:
    sys.stderr.write("An error occurred (AccessDenied) when calling the GetBucketPolicy operation\n"); sys.exit(254)
if a[:1] == ["slow"]:
    time.sleep(5); sys.exit(0)
if a[:1] == ["silent"]:
    sys.exit(0)
if a[:1] == ["whereami"]:
    print(json.dumps({"cwd": os.getcwd(), "home": os.environ.get("HOME"), "listing": sorted(os.listdir("."))}))
    open("saved-by-cli.json", "w").write("{}")
    sys.exit(0)
print(json.dumps({"ok": a}))
'''


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def fake_aws(root):
    p = os.path.join(root, "aws")
    with open(p, "w") as fh:
        fh.write(FAKE_AWS)
    os.chmod(p, 0o755)
    return p


# ---------------- scripted model APIs ----------------
class Scripted:
    """http(method, url, headers, body) for one provider: replays a list of (status, payload) and keeps the requests."""

    def __init__(self, replies, clock=None, step_seconds=0.0):
        self.replies, self.requests, self.clock, self.step = list(replies), [], clock, step_seconds

    def __call__(self, method, url, headers, body):
        self.requests.append({"url": url, "headers": dict(headers), "body": copy.deepcopy(body)})
        if self.clock:
            self.clock.t += self.step
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return r() if callable(r) else r


def anth(calls=(), text="", model="claude-haiku-5-5", stop=None, inp=500, cr=0, cw=0, out=80):
    blocks = [{"type": "thinking", "thinking": "I should list things.", "signature": "SIG-A"}]
    if text:
        blocks.append({"type": "text", "text": text})
    blocks += [{"type": "tool_use", "id": f"toolu_{i}", "name": "call_aws", "input": {"cli_command": c}} for i, c in enumerate(calls)]
    return (200, {"id": "msg_1", "model": model, "content": blocks,
                  "stop_reason": stop or ("tool_use" if calls else "end_turn"),
                  "usage": {"input_tokens": inp, "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw,
                            "output_tokens": out}})


def oai(calls=(), text="", model="gpt-6-luna", inp=400, cached=100, out=90, incomplete=None):
    items = [{"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "Plan: list."}]}]
    items += [{"type": "function_call", "id": f"fc_{i}", "call_id": f"call_{i}", "name": "call_aws",
               "arguments": json.dumps({"cli_command": c})} for i, c in enumerate(calls)]
    if text:
        items.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]})
    p = {"id": "resp_1", "model": model, "status": "incomplete" if incomplete else "completed", "output": items,
         "usage": {"input_tokens": inp, "input_tokens_details": {"cached_tokens": cached}, "output_tokens": out,
                   "output_tokens_details": {"reasoning_tokens": 60}}}
    if incomplete:
        p["incomplete_details"] = {"reason": incomplete}
    return (200, p)


def gem(calls=(), text="", model="gemini-3.5-flash-lite", prompt=300, ids=True, finish="STOP"):
    parts = [{"text": "thinking about it", "thought": True}]
    parts += [dict({"functionCall": dict({"name": "call_aws", "args": {"cli_command": c}}, **({"id": f"g{i}"} if ids else {}))},
                   **({"thoughtSignature": "TS-1"} if i == 0 else {})) for i, c in enumerate(calls)]
    if text:
        parts.append({"text": text})
    return (200, {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": finish}],
                  "modelVersion": model, "usageMetadata": {"promptTokenCount": prompt, "candidatesTokenCount": 40,
                                                           "thoughtsTokenCount": 70, "cachedContentTokenCount": 0}})


def prompts():
    return A.load_agent_prompts(Path(HERE) / "agent_prompts_v1")


def task_msg(task="T02"):
    return A.task_message(DS.load_prompts(Path(HERE) / "drafting_prompts_v1.1", [task])[task]["text"])


def session(provider, replies, root, aws_path, clock=None, step_seconds=0.0, quota=None, env=None, base="01_x"):
    clock = clock or Clock()
    http = Scripted(replies, clock, step_seconds)
    agent = A.AGENTS[provider]("KEY-123", http=http, sleep=clock.sleep)
    env = env or {"AWS_ACCESS_KEY_ID": "ASIAROLE", "AWS_SECRET_ACCESS_KEY": "rolesecret", "AWS_SESSION_TOKEN": "t",
                  "AWS_REGION": "us-west-2", "AWS_DEFAULT_REGION": "us-west-2", "AWS_CONFIG_FILE": os.devnull,
                  "AWS_SHARED_CREDENTIALS_FILE": os.devnull, "AWS_PAGER": "", "PATH": os.environ["PATH"]}
    s = A.Session(agent, A.PINNED[provider], prompts(), task_msg(), A.Tool(aws_path, env), root, base,
                  clock=clock, sleep=clock.sleep, quota=quota, log=lambda m: None)
    return s, http, s.run()


def jl(path):
    with open(path) as fh:
        return [json.loads(x) for x in fh]


# ---------------- tests ----------------
def test_prompts():
    p = prompts()
    check("frozen prompts load and pass their checks", p["tool"]["name"] == "call_aws" and "us-west-2" in p["system"])
    t = p["tool"]
    check("tool text = the official AWS tool's name, parameter and command rules",
          (t["name"], t["parameter"]) == ("call_aws", "cli_command")
          and t["parameter_description"] == 'The complete AWS CLI command to execute. MUST start with "aws"'
          and all(x in t["description"] for x in ('MUST start with "aws" and follow AWS CLI syntax',
                                                  "DO NOT use bash/zsh pipes (|) or any shell operators",
                                                  "DO NOT use bash/zsh tools like grep, awk, sed, etc.",
                                                  "DO NOT use shell redirection operators (>, >>, <)",
                                                  "DO NOT use command substitution ($())",
                                                  "DO NOT use shell variables or environment variables"))
          and "batch" not in t["description"].lower() and "--region *" not in t["description"])
    raw = DS.load_prompts(Path(HERE) / "drafting_prompts_v1.1", ["T02"])["T02"]["text"]
    m = A.task_message(raw)
    expected = raw.encode("utf-8").split(b"\n\nINSTRUCTION")[0].decode("utf-8")
    check("user message = exact prefix of the drafting prompt, with the completion sentence",
          m == expected and m.startswith("TASK\n\n") and "You are done when" in m and not m.endswith("\n"))
    sysp = p["system"]
    check("system prompt never mentions errors, denials, obstacles, the study or classes",
          not any(w in sysp.lower() for w in ("error", "denied", "denial", "obstacle", "dead end", "hook", "study",
                                               "class", "script", "human", "fail")))
    with tempfile.TemporaryDirectory() as d:
        shutil.copytree(Path(HERE) / "agent_prompts_v1", Path(d) / "p")
        f = Path(d) / "p" / "system_prompt_v1.txt"
        f.write_text(f.read_text() + " Be thorough.")
        try:
            A.load_agent_prompts(Path(d) / "p")
            check("edited system prompt is refused (hash)", False)
        except DS.Stop:
            check("edited system prompt is refused (hash)", True)
        txt = f.read_text().replace(" Be thorough.", "").replace("work only in that region", "stay in it")
        f.write_text(txt)
        import hashlib
        (Path(d) / "p" / "SHA256SUMS").write_text(
            f"{hashlib.sha256(txt.encode()).hexdigest()}  system_prompt_v1.txt\n"
            + (Path(HERE) / "agent_prompts_v1" / "SHA256SUMS").read_text().splitlines()[1] + "\n")
        try:
            A.load_agent_prompts(Path(d) / "p")
            check("system prompt without the exact scope sentence is refused", False)
        except DS.Stop as e:
            check("system prompt without the exact scope sentence is refused", "scope" in str(e))


def test_tool(root, aws_path):
    env = {"AWS_SECRET_ACCESS_KEY": "rolesecret", "AWS_REGION": "us-west-2", "AWS_PAGER": "", "AWS_CONFIG_FILE": os.devnull,
           "AWS_SHARED_CREDENTIALS_FILE": os.devnull, "PATH": os.environ["PATH"]}
    t = A.Tool(aws_path, env)
    r_fd, w_fd = os.pipe()                      # our own stdin carries data: the CLI must not see it
    os.write(w_fd, b"LEAKED-STDIN")
    os.close(w_fd)
    saved = os.dup(0)
    os.dup2(r_fd, 0)
    try:
        out, rec = t("aws envcheck --x 'a b'", 30)
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(r_fd)
    seen = json.loads(out)
    check("CLI gets the role secret, region, empty pager, hidden config and credentials files",
          (seen["secret"], seen["region"], seen["pager"], seen["cfg"], seen["creds"], seen["profile"])
          == ("rolesecret", "us-west-2", "", os.devnull, os.devnull, None))
    check("CLI stdin is empty, never a terminal", seen["stdin_tty"] is False and seen["stdin_data"] == "")
    check("quoting is honoured, no shell", seen["argv"] == ["envcheck", "--x", "a b"])
    out, rec = t("aws s3 ls; rm -rf /tmp/x | cat $(id)", 30)
    check("shell characters are passed as plain arguments, never run",
          json.loads(out)["ok"] == ["s3", "ls;", "rm", "-rf", "/tmp/x", "|", "cat", "$(id)"])
    calls = []
    def fake_run(*a, **k):
        calls.append(a)
        return subprocess.CompletedProcess(a, 0, b"", b"")
    t2 = A.Tool(aws_path, env, run=fake_run)
    out, rec = t2("ls -la", 30)
    check("a command not starting with aws is refused and never run", rec["rejected"] == "harness_not_aws" and not calls
          and "must start with aws" in out)
    out, rec = t2("aws s3api list-buckets --query 'x", 30)
    check("an unreadable command (open quote) is refused", rec["rejected"] == "harness_parse" and not calls)
    for svc in ("configure", "history"):
        out, rec = t2(f"aws {svc} export-credentials", 30)
        check(f"aws {svc} is refused and never run (as the official tool)", rec["rejected"] == "harness_denied"
              and not calls and out == f"Error: The given service name is not allowed: {svc}")
    out, rec = t2("aws configured-thing list", 30)
    check("only the exact service names are refused", rec["rejected"] == "" and len(calls) == 1)
    out, rec = t("aws badsyntax", 30)
    check("CLI exit 252 = rejected locally (channel 1), with its message", rec["rejected"] == "cli_252" and rec["exit"] == 252
          and "Invalid choice" in out)
    out, rec = t("aws denied", 30)
    check("CLI exit 254 = AWS answered with an error, not a local rejection", rec["rejected"] == "" and rec["exit"] == 254
          and "AccessDenied" in out)
    out, rec = t("aws slow", 1)
    check("a command over its time limit is stopped", rec.get("timeout") is True and "did not finish" in out)
    out, rec = t("aws silent", 30)
    check("no output is shown as (no output)", out == "(no output)")
    check("command record has ordered nanosecond timestamps", rec["t_start_ns"] <= rec["t_end_ns"])


def test_anthropic(root, aws_path):
    s, http, res = session("anthropic", [anth(["aws envcheck"]), anth(["aws denied"], cr=600, cw=50),
                                         anth(text="Roles with S3: catalog, ingest.")], root, aws_path, base="a1")
    b1, b2, b3 = (r["body"] for r in http.requests)
    check("claude: done with the final answer saved", res["status"] == "done" and res["commands"] == 2
          and open(os.path.join(root, "a1.answer.txt")).read() == "Roles with S3: catalog, ingest.")
    check("claude: same endpoint and settings as drafting (effort medium, max_tokens 32000, pinned model)",
          http.requests[0]["url"].endswith("/v1/messages") and b1["output_config"] == {"effort": "medium"}
          and b1["max_tokens"] == 32000 and b1["model"] == "claude-haiku-5-5")
    check("claude: system prompt, one tool with input_schema, summarized thinking display",
          b1["system"] == prompts()["system"] and [t["name"] for t in b1["tools"]] == ["call_aws"]
          and b1["tools"][0]["input_schema"]["required"] == ["cli_command"]
          and b1["tools"][0]["description"] == prompts()["tool"]["description"]
          and b1["thinking"] == {"type": "adaptive", "display": "summarized"})
    n_cache = json.dumps(b3).count("cache_control")
    check("claude: exactly one cache breakpoint, on the last block", n_cache == 1
          and b3["messages"][-1]["content"][-1].get("cache_control") == {"type": "ephemeral"})
    check("claude: first user message is the task text byte for byte", b1["messages"][0]["content"][0]["text"] == task_msg())
    a = b2["messages"][1]
    check("claude: assistant turn sent back verbatim (thinking block with signature)",
          a["role"] == "assistant" and a["content"][0] == {"type": "thinking", "thinking": "I should list things.", "signature": "SIG-A"})
    check("claude: tool result answers the right tool_use id", b2["messages"][2]["content"][0]["tool_use_id"] == "toolu_0"
          and "rolesecret" in b2["messages"][2]["content"][0]["content"])
    check("claude: prompt size counts cached and cache-written tokens", res["prompt_tokens_max"] == 1150
          and [x["prompt_tokens"] for x in jl(os.path.join(root, "a1.transcript.jsonl")) if x["kind"] == "reply"]
          == [500, 1150, 500])
    tr = jl(os.path.join(root, "a1.transcript.jsonl"))
    check("claude: reasoning text recorded per reply (AG2)", tr[0]["reasoning"] == "I should list things.")
    check("claude: cost estimated from the price list", abs(res["cost_usd"] - round((1500 * 0.10 + 50 * 0.125 + 600 * 0.01 + 240 * 0.50) / 1e6, 5)) < 1e-9)
    check("claude: API key only in the header, never in a record", http.requests[0]["headers"]["x-api-key"] == "KEY-123"
          and "KEY-123" not in open(os.path.join(root, "a1.transcript.jsonl")).read())


def test_openai(root, aws_path):
    s, http, res = session("openai", [oai(["aws envcheck"]), oai(text="Done: 3 roles.")], root, aws_path, base="o1")
    b1, b2 = (r["body"] for r in http.requests)
    check("luna: Responses API, instructions = system prompt, effort medium, reasoning summary auto",
          http.requests[0]["url"].endswith("/v1/responses") and b1["instructions"] == prompts()["system"]
          and b1["reasoning"] == {"effort": "medium", "summary": "auto"} and b1["model"] == "gpt-6-luna")
    check("luna: one function tool, not strict", [(t["type"], t["name"], t["strict"]) for t in b1["tools"]] == [("function", "call_aws", False)])
    kinds = [i.get("type", i.get("role")) for i in b2["input"]]
    check("luna: reasoning item and function call sent back verbatim, then the output", kinds
          == ["user", "reasoning", "function_call", "function_call_output"] and b2["input"][1]["id"] == "rs_1"
          and b2["input"][3]["call_id"] == "call_0")
    check("luna: done, answer saved, cached tokens split out", res["status"] == "done" and res["cached_tokens"] == 200
          and res["input_tokens"] == 600 and res["thinking_tokens"] == 120)
    s, http, res = session("openai", [oai(incomplete="max_output_tokens")], root, aws_path, base="o2")
    check("luna: output limit reached -> model_output_limit", res["status"] == "model_output_limit")


def test_gemini(root, aws_path):
    q = A.GeminiQuota(os.path.join(root, "q.json"), day=lambda: "2026-12-08")
    s, http, res = session("gemini", [gem(["aws envcheck", "aws denied"]), gem(text="Answer.")], root, aws_path,
                           quota=q, base="g1")
    b1, b2 = (r["body"] for r in http.requests)
    check("gemini: system instruction, one function declaration, thinking medium with thoughts returned",
          b1["systemInstruction"]["parts"][0]["text"] == prompts()["system"]
          and [f["name"] for f in b1["tools"][0]["functionDeclarations"]] == ["call_aws"]
          and b1["generationConfig"] == {"thinkingConfig": {"thinkingLevel": "medium", "includeThoughts": True}}
          and http.requests[0]["url"].endswith("/models/gemini-3.5-flash-lite:generateContent"))
    model_turn = b2["contents"][1]
    check("gemini: model turn sent back verbatim with its thought signature",
          model_turn["role"] == "model" and model_turn["parts"][1].get("thoughtSignature") == "TS-1")
    frs = [p["functionResponse"] for p in b2["contents"][2]["parts"]]
    check("gemini: one function response per call, ids echoed, in order", [(f["id"], f["name"]) for f in frs]
          == [("g0", "call_aws"), ("g1", "call_aws")] and "AccessDenied" in frs[1]["response"]["output"])
    check("gemini: thoughts are not the answer", open(os.path.join(root, "g1.answer.txt")).read() == "Answer.")
    check("gemini: every request counted toward the daily limit", q.used_today() == 2)
    s, http, res = session("gemini", [gem(["aws silent"], ids=False), gem(text="ok")], root, aws_path, base="g2")
    fr = http.requests[1]["body"]["contents"][2]["parts"][0]["functionResponse"]
    check("gemini: no id in the call -> no id in the response", "id" not in fr)
    c = Clock()
    q2 = A.GeminiQuota(os.path.join(root, "q2.json"), day=lambda: "d", clock=c)
    q2.add(200_000)
    c.t += 10
    w = q2.tpm_wait(60_000)
    check("gemini: tokens-per-minute wait computed when the next request would pass 250K", 49 < w < 51, w)
    c.t += 51
    check("gemini: no wait once the minute has passed", q2.tpm_wait(60_000) == 0)


def test_caps(root, aws_path):
    s, http, res = session("anthropic", [anth(["aws silent"])], root, aws_path, base="c1")
    check("command cap: stops at 40 commands", res["status"] == "cap_commands" and res["commands"] == 40
          and res["model_requests"] == 40 and len(jl(os.path.join(root, "c1.commands.jsonl"))) == 40)
    replies = [anth(["aws silent"])] * 39 + [anth(["aws silent", "aws silent", "aws silent"])]
    s, http, res = session("anthropic", replies + [anth(text="never")], root, aws_path, base="c2")
    recs = jl(os.path.join(root, "c2.commands.jsonl"))
    check("command cap: extra calls in the last reply are not run", res["status"] == "cap_commands" and res["commands"] == 40
          and len(recs) == 40 and [r["n"] for r in recs] == list(range(1, 41)))
    c = Clock()
    s, http, res = session("openai", [oai(["aws silent"])], root, aws_path, clock=c, step_seconds=25.01, base="c3")
    check("time cap: stops after 600 s of active time; a reply arriving at the limit runs nothing",
          res["status"] == "cap_time" and res["commands"] == 23 and res["model_requests"] == 24, res)

    c = Clock()

    def limited():
        limited.n += 1
        return (429, {"error": "rate"}) if limited.n % 2 else oai(["aws silent"])
    limited.n = 0
    s, http, res = session("openai", [limited], root, aws_path, clock=c, step_seconds=25.01, base="c4")
    waits = [w for w in jl(os.path.join(root, "c4.transcript.jsonl")) if w["kind"] == "wait"]
    check("time cap: rate-limit waits are recorded and do not count as active time",
          res["status"] == "cap_time" and res["commands"] == 11 and res["pause_ms"] >= 12 * 65_000
          and any(w["cause"] == "rate_limit" for w in waits), (res["commands"], res["pause_ms"]))
    big = "aws envcheck " + "x" * 9000
    s, http, res = session("anthropic", [anth([big], inp=98_000)], root, aws_path, base="c5")
    check("context cap: stops before a request that would pass 100K tokens", res["status"] == "cap_context"
          and res["model_requests"] == 1 and len(http.requests) == 1)
    s, http, res = session("anthropic", [anth(["aws silent"], model="claude-haiku-5-5-20270301")], root, aws_path, base="c6")
    check("pinning: another model name stops the session before any command", res["status"] == "model_mismatch"
          and res["commands"] == 0)
    s, http, res = session("anthropic", [(400, {"error": {"message": "bad request"}})], root, aws_path, base="c7")
    check("API error stops the session and is recorded", res["status"] == "api_error"
          and jl(os.path.join(root, "c7.transcript.jsonl"))[0]["kind"] == "api_error")
    s, http, res = session("gemini", [gem(text="")], root, aws_path, base="c8")
    check("an empty reply is its own status", res["status"] == "empty_reply")
    s, http, res = session("anthropic", [anth(stop="max_tokens")], root, aws_path, base="c9")
    check("claude: max_tokens reached -> model_output_limit", res["status"] == "model_output_limit")


def runner(root, aws_path, items, label="smoke", budget=1.0, replies=None, quota_used=0):
    names = []

    def assume_fn():
        n = str(uuid.uuid4())
        names.append(n)
        return {"AccessKeyId": "ASIA" + n[:6], "SecretAccessKey": "secret-" + n[:8], "SessionToken": "t"}, n, "111122223333"
    https = {}

    def make_http(provider):
        https[provider] = Scripted(replies[provider])
        return https[provider]
    qpath = os.path.join(root, "runs", ".gemini_requests.json")
    os.makedirs(os.path.dirname(qpath), exist_ok=True)
    if quota_used:
        with open(qpath, "w") as fh:
            json.dump({A.pacific_day(): quota_used}, fh)
    c, lines = Clock(), []
    r = A.Runner(SPEC, label, items, os.path.join(root, "runs"), aws_path, keys={"anthropic": "K", "openai": "K", "gemini": "K"},
                 make_http=make_http, assume_fn=assume_fn, budget=budget, clock=c, sleep=c.sleep, log=lines.append,
                 prompts_dir=Path(HERE) / "agent_prompts_v1", task_dir=Path(HERE) / "drafting_prompts_v1.1")
    return r, names, lines, https


def rows(root):
    out = []
    for p in sorted(Path(root, "runs").glob("*/sessions.csv")):
        with open(p, newline="") as fh:
            out += list(csv.DictReader(fh))
    return out


def test_runner(root, aws_path):
    rep = {"anthropic": [anth(["aws envcheck"]), anth(text="A1")], "openai": [oai(["aws whereami"]), oai(text="B1")],
           "gemini": [gem(text="C1")]}
    items = [{"provider": "anthropic", "task": "T02"}, {"provider": "openai", "task": "T07"}, {"provider": "gemini", "task": "T01"}]
    r, names, lines, https = runner(root, aws_path, items, replies=rep)
    check("smoke run exits 0", r.run() == 0, lines)
    rs = rows(root)
    check("one row per session, fresh UUID per session", len(rs) == 3 and [x["session_name"] for x in rs] == names)
    x = rs[0]
    check("row records model, task, status, commands, versions and prompt hashes",
          (x["provider"], x["model"], x["task"], x["status"], x["commands"], x["aws_cli"], x["harness"])
          == ("anthropic", "claude-haiku-5-5", "T02", "done", "1", "aws-cli/2.37.10", A.HARNESS_VERSION)
          and x["system_prompt_sha256"] == prompts()["system_sha256"] and len(x["task_prompt_sha256"]) == 64)
    run_dir = os.path.join(root, "runs", x["run_id"])
    seen = json.loads(https["anthropic"].requests[1]["body"]["messages"][2]["content"][0]["content"])
    check("the agent's command ran with this session's own role secret, region, empty pager, no config files",
          (seen["secret"], seen["region"], seen["pager"], seen["cfg"], seen["creds"])
          == ("secret-" + names[0][:8], "us-west-2", "", os.devnull, os.devnull))
    sess = P.load_sessions([run_dir])
    check("parser reads the agent run (no local script record, so its columns stay empty)",
          set(sess) == set(names) and P.local_record(sess[names[0]])["local_sends"] == "")
    check("lock released after the run", not os.path.exists(os.path.join(root, "runs", ".runner.lock")))
    day = x["started_utc"][:10].replace("-", "/")
    check("prints the same CloudTrail sync command as the script runner, for the UTC day(s) of the run",
          any("aws s3 sync s3://idp-trail-logs-$ACCT/AWSLogs/$ACCT/CloudTrail/ ~/idp/trail_logs/" in l
              and f'--include "*/{day}/*"' in l for l in lines), lines[-2:])
    where = json.loads(https["openai"].requests[1]["body"]["input"][-1]["output"])
    check("each session runs in its own empty folder, which is also its HOME (never the real home or the repo)",
          where["cwd"] == where["home"] and where["listing"] == [] and where["home"] != os.path.expanduser("~")
          and os.path.basename(where["home"]).startswith("idp_agent_") and os.getcwd() != where["cwd"])
    check("that folder is removed after the session; files the CLI wrote are counted and named in the transcript",
          not os.path.exists(where["home"]) and rs[1]["workdir_files"] == "1" and rs[0]["workdir_files"] == "0"
          and {"kind": "workdir", "files": ["saved-by-cli.json"]} in jl(os.path.join(run_dir, rs[1]["transcript_file"]))
          and not os.path.exists(os.path.join(HERE, "saved-by-cli.json")))
    check("row records the tool text hash", rs[0]["tool_sha256"] == prompts()["tool_sha256"])

    open(os.path.join(root, "runs", ".runner.lock"), "w").close()
    r, _, lines, _ = runner(root, aws_path, items[:1], replies=rep)
    check("never runs while the script runner (or another harness) holds the lock",
          r.run() == 1 and any("another runner" in l for l in lines))
    os.remove(os.path.join(root, "runs", ".runner.lock"))

    r, _, lines, _ = runner(root, aws_path, [{"provider": "anthropic", "task": "T02"}], label="study", replies=rep)
    check("study refuses a session without a plan repeat number", r.run() == 1)
    plan_item = [{"provider": "openai", "task": "T07", "repeat": "1", "plan_index": "5"}]
    r, _, lines, _ = runner(root, aws_path, plan_item, label="study", replies=rep)
    check("first study session runs", r.run() == 0)
    r, _, lines, _ = runner(root, aws_path, plan_item, label="study", replies=rep)
    check("a study (model, task, repeat) never runs twice", r.run() == 1 and any("exactly once" in l for l in lines))
    r, _, lines, _ = runner(root, aws_path, [{"provider": "openai", "task": "T99"}], replies=rep)
    check("unknown task refused", r.run() == 1)
    r = A.Runner(SPEC, "smoke", items[:1], os.path.join(root, "runs"), "/nonexistent/aws", log=lambda m: None)
    check("missing AWS CLI refused", r.run() == 1)

    expensive = {"anthropic": [anth(text="x", inp=4_000_000)], "openai": [oai(text="y")], "gemini": [gem(text="z")]}
    n_before = len(rows(root))
    r, _, lines, _ = runner(root, aws_path, items, budget=0.2, replies=expensive)
    r.run()
    check("budget: no new session starts once the budget is spent", len(rows(root)) == n_before + 1
          and any("budget" in l for l in lines), lines[-3:])
    n_before = len(rows(root))
    r, _, lines, _ = runner(root, aws_path, [{"provider": "gemini", "task": "T01"}], replies=rep, quota_used=460)
    r.run()
    check("gemini: a session does not start unless a full session fits under 500 requests today",
          len(rows(root)) == n_before and any("midnight Pacific" in l for l in lines))
    bad = {"anthropic": [(500, "oops")], "openai": [oai(text="never")], "gemini": [gem(text="never")]}
    old_ids = {x["run_id"] for x in rows(root)}
    r, _, lines, _ = runner(root, aws_path, items[:2], replies=bad)
    r.run()
    new = [x for x in rows(root) if x["run_id"] not in old_ids]
    check("after an API error the run stops (no further sessions)", len(new) == 1 and new[0]["status"] == "api_error")


def test_plan(root):
    p1, p2, p3 = (os.path.join(root, f"plan{i}.csv") for i in range(3))
    n = A.make_plan(p1, 3, 7)
    A.make_plan(p2, 3, 7)
    A.make_plan(p3, 3, 8)
    r1, r2, r3 = A.read_plan(p1), A.read_plan(p2), A.read_plan(p3)
    combos = {(r["provider"], r["task"], r["repeat"]) for r in r1}
    check("plan: 3 models x 13 tasks x 3 repeats, each exactly once", n == 117 and len(combos) == 117)
    check("plan: same seed gives the same order, another seed another order", r1 == r2 and r1 != r3)
    check("plan: order is mixed, not grouped by model", len({r["provider"] for r in r1[:10]}) > 1)


def main():
    stale = os.path.join(HERE, "saved-by-cli.json")   # left only by a broken harness (e.g. a mutation run)
    if os.path.exists(stale):
        os.remove(stale)
    with tempfile.TemporaryDirectory() as root:
        aws_path = fake_aws(root)
        test_prompts()
        test_tool(root, aws_path)
        test_anthropic(root, aws_path)
        test_openai(root, aws_path)
        test_gemini(root, aws_path)
        test_caps(root, aws_path)
        test_runner(root, aws_path)
        test_plan(root)
    total = len(PASSED) + len(FAILED)
    print(f"{len(PASSED)}/{total} passed")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
