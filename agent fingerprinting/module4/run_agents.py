#!/usr/bin/env python3
"""
Agent harness: runs one AI agent per session on one task, through the study role.

Each session (same mechanism as the script runner, C4): a fresh role session from assume.py with a random
UUID name; the agent's only tool is call_aws(cli_command) (AG4, interface and command rules copied from the
official AWS API MCP server), which runs one AWS CLI command on this machine with the role credentials only
(config and credentials files hidden, region us-west-2 set) in an empty folder that is also its HOME;
aws configure and aws history are refused, as in the official tool. The loop: model -> command -> output back to the model -> ... until the model answers
or a cap stops it (AG1: 40 commands or 10 minutes of active time; AG5: 100,000 prompt tokens).

Models (pinned, rule of 30 Oct): anthropic claude-haiku-5-5 (Messages API), openai gpt-6-luna (Responses
API), gemini gemini-3.5-flash-lite (Gemini API, free tier). Effort medium for all. Prompts: agent_prompts_v1
(system prompt + tool), user message = "TASK" part of drafting_prompt_v1.1_Txx.txt byte for byte.
The returned model name is checked on every reply; any other name stops the session.

  python run_agents.py --spec idp_account_spec_v0.3.yaml --label smoke --pick anthropic/T02
  python run_agents.py --make-plan ~/idp/agent_plan.csv --repeats 3 --seed 20261208
  python run_agents.py --spec idp_account_spec_v0.3.yaml --label study --plan ~/idp/agent_plan.csv --count 5

Labels: smoke and pilot sessions are never study data; a study (model, task, repeat) runs at most once.
Never runs together with the script runner (shared lock). Gemini: requests per day are counted and a session
does not start unless a full session still fits under the free limit.
Writes a private run folder ~/idp/runs/<label>_<stamp>/: sessions.csv, and per session
NN_<session>.commands.jsonl (local record of every command, AG2), .transcript.jsonl (every request/reply),
.answer.txt (final answer). Measurement records are never used as features.
"""
import argparse
import csv
import datetime
import json
import os
import platform
import random
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml

import assume
import draft_scripts as DS

HARNESS_VERSION = "1.1"
HERE = Path(__file__).resolve().parent
PROMPTS = HERE / "agent_prompts_v1"
TASK_PROMPTS = HERE / "drafting_prompts_v1.1"
SCOPE_SHA256 = "7c86ab05fe2ce56e892faa10238acbb9e364ac39e199549d44105018d3e9ccae"
READONLY_LINE = "You may use any AWS read-only API (Describe*, List*, Get*)."
PINNED = {"anthropic": "claude-haiku-5-5", "openai": "gpt-6-luna", "gemini": "gemini-3.5-flash-lite"}
EFFORT = "medium"
MAX_COMMANDS = 40              # AG1
MAX_ACTIVE_SECONDS = 600       # AG1: wall clock minus recorded forced pauses
MAX_PROMPT_TOKENS = 100_000    # AG5 (provisional; re-checked at the 2 to 3 Jan smoke sessions)
CMD_TIMEOUT = 120
CHARS_PER_TOKEN = 3            # conservative estimate for text not yet counted by a model
GEMINI_RPD = 500
GEMINI_TPM = 250_000
GEMINI_SESSION_RESERVE = MAX_COMMANDS + 6
PRICES = {   # USD per million tokens (File B s4.1, s4.2; prompts under 100K / 272K); Gemini free tier
    "anthropic": {"in": 0.10, "cache_write": 0.125, "cache_read": 0.01, "out": 0.50},
    "openai": {"in": 0.10, "cache_read": 0.01, "out": 0.50},
    "gemini": {"in": 0.0, "cache_read": 0.0, "out": 0.0},
}
FIELDS = ["run_id", "idx", "session_name", "label", "provider", "model", "task", "repeat", "plan_index", "draft",
          "started_utc", "ended_utc", "duration_ms", "active_ms", "pause_ms", "status", "commands",
          "rejected_locally", "model_requests", "prompt_tokens_max", "input_tokens", "cached_tokens",
          "output_tokens", "thinking_tokens", "cost_usd", "commands_file", "transcript_file", "answer_file",
          "calls_file", "workdir_files", "region", "aws_cli", "python", "harness", "system_prompt_sha256",
          "tool_sha256", "task_prompt_sha256"]
STATUSES = ("done", "cap_commands", "cap_time", "cap_context", "model_mismatch", "model_output_limit",
            "api_error", "empty_reply")


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def iso(t):
    return t.isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --------------------------------------------------------------------------- prompts

def load_agent_prompts(prompts_dir=PROMPTS):
    sums = {}
    for line in (prompts_dir / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, name = line.split()
            sums[name.lstrip("*")] = digest
    out = {}
    for name in ("system_prompt_v1.txt", "tool_v1.json"):
        data = (prompts_dir / name).read_bytes()
        if DS.sha256_bytes(data) != sums.get(name):
            raise DS.Stop(f"{name} does not match agent_prompts_v1/SHA256SUMS")
        out[name] = (data.decode("utf-8"), sums[name])
    system, sys_sha = out["system_prompt_v1.txt"]
    lines = system.split("\n")
    if not any(DS.sha256_bytes(x.encode()) == SCOPE_SHA256 for x in lines):
        raise DS.Stop("system prompt does not contain the shared scope sentence (SHA-256 7c86ab05...)")
    if READONLY_LINE not in lines:
        raise DS.Stop("system prompt does not contain the read-only line of the drafting prompt")
    tool = json.loads(out["tool_v1.json"][0])
    if set(tool) != {"name", "description", "parameter", "parameter_description"}:
        raise DS.Stop("tool_v1.json must have exactly: name, description, parameter, parameter_description")
    return {"system": system, "system_sha256": sys_sha, "tool": tool, "tool_sha256": out["tool_v1.json"][1]}


def task_message(prompt_text):
    """The 'TASK' part of a drafting prompt, byte for byte (requirement 7)."""
    end = prompt_text.index("\n\nINSTRUCTION")
    msg = prompt_text[:end]
    if not msg.startswith("TASK\n\n") or not prompt_text.startswith(msg):
        raise DS.Stop("unexpected drafting prompt layout")
    return msg


# --------------------------------------------------------------------------- the tool

DENIED_SERVICES = ("configure", "history")   # as the official AWS API MCP server (core/parser/parser.py)


class Tool:
    """call_aws(cli_command): runs one AWS CLI command with the role credentials only, in the session's own
    empty folder (also its HOME, so no alias file, cache or other local file of this machine is read)."""

    def __init__(self, aws_path, env, cwd=None, clock=time.monotonic_ns, run=subprocess.run):
        self.aws, self.env, self.cwd, self.clock, self.run = aws_path, env, cwd, clock, run

    def __call__(self, command, timeout):
        t0 = self.clock()
        rec = {"command": command, "t_start_ns": t0}
        try:
            argv = shlex.split(command) if isinstance(command, str) else None
        except ValueError:
            argv = None
        if not argv:
            out = "Error: the command could not be read."
            rec.update(exit=None, rejected="harness_parse")
        elif argv[0] != "aws":
            out = "Error: the command must start with aws."
            rec.update(exit=None, rejected="harness_not_aws")
        elif len(argv) > 1 and argv[1] in DENIED_SERVICES:
            out = f"Error: The given service name is not allowed: {argv[1]}"
            rec.update(exit=None, rejected="harness_denied")
        else:
            try:
                p = self.run([self.aws] + argv[1:], env=self.env, cwd=self.cwd, stdin=subprocess.DEVNULL,
                             capture_output=True, timeout=timeout)
                stdout, stderr = p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
                out = (stdout + stderr) or "(no output)"
                rec.update(exit=p.returncode, rejected="cli_252" if p.returncode == 252 else "",
                           stdout_bytes=len(p.stdout), stderr_head=stderr[:300])
            except subprocess.TimeoutExpired:
                out = f"Error: the command did not finish within {timeout} seconds."
                rec.update(exit=None, rejected="", timeout=True)
        rec["t_end_ns"] = self.clock()
        rec["output_chars"] = len(out)
        return out, rec


# --------------------------------------------------------------------------- providers

class AgentMixin:
    """Tool-use conversation on top of the drafting providers (same endpoints, keys, headers, pacing)."""

    def setup(self, system, tool, task_msg):
        self.system, self.tool_def = system, tool
        self.history = self.first_history(task_msg)

    def param_schema(self):
        arg = self.tool_def["parameter"]
        return {"type": "object", "properties": {arg: {"type": "string",
                "description": self.tool_def["parameter_description"]}}, "required": [arg]}


class AnthropicAgent(AgentMixin, DS.AnthropicProvider):
    def first_history(self, task_msg):
        return [{"role": "user", "content": [{"type": "text", "text": task_msg}]}]

    def body(self, model_id):
        msgs = json.loads(json.dumps(self.history))
        msgs[-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}   # one breakpoint: whole prefix cached
        return {"model": model_id, "max_tokens": DS.ANTHROPIC_MAX_TOKENS, "system": self.system,
                "tools": [{"name": self.tool_def["name"], "description": self.tool_def["description"],
                           "input_schema": self.param_schema()}],
                "messages": msgs, "output_config": {"effort": EFFORT},
                "thinking": {"type": "adaptive", "display": "summarized"}}

    def step(self, model_id):
        body = self.body(model_id)
        p = self._call("POST", f"{self.base}/messages", body)
        blocks = p.get("content") or []
        self.history.append({"role": "assistant", "content": blocks})   # verbatim: thinking blocks kept
        u = p.get("usage") or {}
        cached = (u.get("cache_read_input_tokens") or 0)
        written = (u.get("cache_creation_input_tokens") or 0)
        stop = p.get("stop_reason")
        return {"raw": p, "request": body, "model": p.get("model"),
                "calls": [(b["id"], (b.get("input") or {}).get(self.tool_def["parameter"])) for b in blocks
                          if b.get("type") == "tool_use"],
                "text": "".join(b.get("text", "") for b in blocks if b.get("type") == "text"),
                "reasoning": "\n".join(b.get("thinking", "") for b in blocks if b.get("type") == "thinking"),
                "output_limit": stop == "max_tokens",
                "prompt_tokens": (u.get("input_tokens") or 0) + cached + written,
                "usage": {"input": u.get("input_tokens") or 0, "cache_write": written, "cached": cached,
                          "output": u.get("output_tokens") or 0, "thinking": None}}

    def add_results(self, results):
        self.history.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": cid, "content": out} for cid, out in results]})

    def cost(self, u):
        pr = PRICES["anthropic"]
        return (u["input"] * pr["in"] + u["cache_write"] * pr["cache_write"] + u["cached"] * pr["cache_read"]
                + u["output"] * pr["out"]) / 1e6


class OpenAIAgent(AgentMixin, DS.OpenAIProvider):
    def first_history(self, task_msg):
        return [{"role": "user", "content": task_msg}]

    def body(self, model_id):
        return {"model": model_id, "instructions": self.system, "input": self.history,
                "tools": [{"type": "function", "name": self.tool_def["name"],
                           "description": self.tool_def["description"], "parameters": self.param_schema(),
                           "strict": False}],
                "reasoning": {"effort": EFFORT, "summary": "auto"}}

    def step(self, model_id):
        body = self.body(model_id)
        p = self._call("POST", f"{self.base}/responses", body)
        items = p.get("output") or []
        self.history.extend(items)   # verbatim: reasoning items go back with their function calls
        calls = []
        for it in items:
            if it.get("type") == "function_call":
                try:
                    cmd = json.loads(it.get("arguments") or "{}").get(self.tool_def["parameter"])
                except ValueError:
                    cmd = None
                calls.append((it.get("call_id"), cmd))
        text = "".join(c.get("text", "") for it in items if it.get("type") == "message"
                       for c in it.get("content") or [] if c.get("type") == "output_text")
        reasoning = "\n".join(s.get("text", "") for it in items if it.get("type") == "reasoning"
                              for s in it.get("summary") or [])
        u = p.get("usage") or {}
        cached = (u.get("input_tokens_details") or {}).get("cached_tokens") or 0
        inc = (p.get("incomplete_details") or {}).get("reason")
        return {"raw": p, "request": body, "model": p.get("model"), "calls": calls, "text": text,
                "reasoning": reasoning, "output_limit": inc == "max_output_tokens",
                "prompt_tokens": u.get("input_tokens") or 0,
                "usage": {"input": (u.get("input_tokens") or 0) - cached, "cache_write": 0, "cached": cached,
                          "output": u.get("output_tokens") or 0,
                          "thinking": (u.get("output_tokens_details") or {}).get("reasoning_tokens")}}

    def add_results(self, results):
        self.history.extend({"type": "function_call_output", "call_id": cid, "output": out} for cid, out in results)

    def cost(self, u):
        pr = PRICES["openai"]
        return (u["input"] * pr["in"] + u["cached"] * pr["cache_read"] + u["output"] * pr["out"]) / 1e6


class GeminiAgent(AgentMixin, DS.GeminiProvider):
    def first_history(self, task_msg):
        return [{"role": "user", "parts": [{"text": task_msg}]}]

    def body(self, model_id):
        return {"systemInstruction": {"parts": [{"text": self.system}]}, "contents": self.history,
                "tools": [{"functionDeclarations": [{"name": self.tool_def["name"],
                                                     "description": self.tool_def["description"],
                                                     "parameters": self.param_schema()}]}],
                "generationConfig": {"thinkingConfig": {"thinkingLevel": EFFORT, "includeThoughts": True}}}

    def step(self, model_id):
        body = self.body(model_id)
        p = self._call("POST", f"{self.base}/models/{model_id}:generateContent", body)
        cands = p.get("candidates") or []
        content = (cands[0].get("content") if cands else None) or {"role": "model", "parts": []}
        self.history.append(content)   # verbatim: thought signatures must go back (Gemini 3)
        parts = content.get("parts") or []
        self._last_fc = [x["functionCall"] for x in parts if "functionCall" in x]
        u = p.get("usageMetadata") or {}
        cached = u.get("cachedContentTokenCount") or 0
        finish = cands[0].get("finishReason") if cands else None
        return {"raw": p, "request": body, "model": p.get("modelVersion"),
                "calls": [(fc.get("id") or f"fc{i}", (fc.get("args") or {}).get(self.tool_def["parameter"]))
                          for i, fc in enumerate(self._last_fc)],
                "text": "".join(x.get("text", "") for x in parts if "text" in x and not x.get("thought")),
                "reasoning": "\n".join(x.get("text", "") for x in parts if x.get("thought")),
                "output_limit": finish == "MAX_TOKENS",
                "prompt_tokens": u.get("promptTokenCount") or 0,
                "usage": {"input": (u.get("promptTokenCount") or 0) - cached, "cache_write": 0, "cached": cached,
                          "output": u.get("candidatesTokenCount") or 0, "thinking": u.get("thoughtsTokenCount")}}

    def add_results(self, results):
        parts = []
        for (cid, out), fc in zip(results, self._last_fc):
            fr = {"name": fc.get("name", "call_aws"), "response": {"output": out}}
            if fc.get("id"):
                fr["id"] = fc["id"]
            parts.append({"functionResponse": fr})
        self.history.append({"role": "user", "parts": parts})

    def cost(self, u):
        return 0.0


AGENTS = {"anthropic": AnthropicAgent, "openai": OpenAIAgent, "gemini": GeminiAgent}


# --------------------------------------------------------------------------- Gemini free-tier budget

def pacific_day(t=None):
    from zoneinfo import ZoneInfo
    return (t or now()).astimezone(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")


class GeminiQuota:
    """Requests per day (persisted) and tokens per minute (in memory) for the free tier."""

    def __init__(self, path, day=pacific_day, clock=time.monotonic):
        self.path, self.day, self.clock, self.window = Path(path), day, clock, []

    def used_today(self):
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            data = {}
        return data.get(self.day(), 0)

    def count(self):
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            data = {}
        d = self.day()
        data = {d: data.get(d, 0) + 1}
        self.path.write_text(json.dumps(data))

    def tpm_wait(self, next_tokens):
        """Seconds to wait so the next request keeps the last minute under the TPM limit."""
        t = self.clock()
        self.window = [(ts, n) for ts, n in self.window if t - ts < 60]
        used = sum(n for _, n in self.window)
        if used + next_tokens <= GEMINI_TPM or not self.window:
            return 0.0
        return max(0.0, 60 - (t - self.window[0][0]) + 0.5)

    def add(self, tokens):
        self.window.append((self.clock(), tokens))


# --------------------------------------------------------------------------- one session

class Session:
    def __init__(self, provider, model_id, prompts, task_msg, tool, rec_dir, base, clock=time.monotonic,
                 sleep=time.sleep, quota=None, log=print):
        self.p, self.model_id, self.tool, self.clock, self._sleep, self.quota = provider, model_id, tool, clock, sleep, quota
        self.log = log
        self.pause = 0.0
        self.p.sleep = self.timed_sleep          # every provider wait (pacing, 429, 5xx) is recorded
        if quota is not None:
            http = self.p.http

            def counted(*a, **k):
                quota.count()
                return http(*a, **k)
            self.p.http = counted
        self.p.setup(prompts["system"], prompts["tool"], task_msg)
        self.cmd_f = os.path.join(rec_dir, base + ".commands.jsonl")
        self.tr_f = os.path.join(rec_dir, base + ".transcript.jsonl")
        self.ans_f = os.path.join(rec_dir, base + ".answer.txt")
        self.waits = []

    def timed_sleep(self, s, cause=None):
        cause = cause or ("rate_limit" if s == DS.RATE_LIMIT_WAIT else "server_error" if s == DS.SERVER_ERROR_WAIT
                          else "pacing")
        self.waits.append({"seconds": round(s, 3), "cause": cause, "t_ns": time.time_ns()})
        self.pause += s
        self._sleep(s)

    def write(self, path, obj):
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, default=str) + "\n")

    def run(self):
        t0, commands, rejected, requests = self.clock(), 0, 0, 0
        tot = {"input": 0, "cache_write": 0, "cached": 0, "output": 0, "thinking": 0}
        prompt_max, est_next, cost, answer = 0, 0, 0.0, ""
        status = None
        active = lambda: self.clock() - t0 - self.pause
        while status is None:
            if active() >= MAX_ACTIVE_SECONDS:
                status = "cap_time"
                break
            if est_next > MAX_PROMPT_TOKENS:
                status = "cap_context"
                break
            if self.quota is not None:
                w = self.quota.tpm_wait(est_next)
                if w:
                    self.timed_sleep(w, "tpm_limit")
            try:
                r = self.p.step(self.model_id)
            except DS.Stop as e:
                self.write(self.tr_f, {"kind": "api_error", "error": str(e)})
                status = "api_error"
                break
            requests += 1
            if self.quota is not None:
                self.quota.add(r["prompt_tokens"])
            for k in tot:
                tot[k] += r["usage"].get(k) or 0
            cost += self.p.cost(r["usage"])
            prompt_max = max(prompt_max, r["prompt_tokens"])
            self.write(self.tr_f, {"kind": "reply", "request_n": requests, "t_ns": time.time_ns(), "model": r["model"],
                                   "reasoning": r["reasoning"], "text": r["text"], "calls": r["calls"],
                                   "usage": r["usage"], "prompt_tokens": r["prompt_tokens"], "raw": r["raw"]})
            if r["model"] != self.model_id:
                status = "model_mismatch"
                break
            if r["output_limit"]:
                status = "model_output_limit"
                break
            if not r["calls"]:
                answer = r["text"]
                status = "done" if answer.strip() else "empty_reply"
                break
            results, added = [], len(r["text"]) + sum(len(c or "") + 40 for _, c in r["calls"])
            for cid, cmd in r["calls"]:
                if commands >= MAX_COMMANDS or active() >= MAX_ACTIVE_SECONDS:
                    results.append((cid, "Error: not run, the session limit was reached."))
                    continue
                left = max(1, int(min(CMD_TIMEOUT, MAX_ACTIVE_SECONDS - active())))
                out, rec = self.tool(cmd, left)
                commands += 1
                rejected += bool(rec.get("rejected"))
                rec.update(n=commands, call_id=cid)
                self.write(self.cmd_f, rec)
                results.append((cid, out))
                added += len(out)
            self.p.add_results(results)
            est_next = r["prompt_tokens"] + added // CHARS_PER_TOKEN
            if commands >= MAX_COMMANDS:
                status = "cap_commands"
            elif active() >= MAX_ACTIVE_SECONDS:
                status = "cap_time"
        with open(self.ans_f, "w", encoding="utf-8") as fh:
            fh.write(answer)
        for w in self.waits:
            self.write(self.tr_f, {"kind": "wait", **w})
        return {"status": status, "commands": commands, "rejected_locally": rejected, "model_requests": requests,
                "prompt_tokens_max": prompt_max, "input_tokens": tot["input"] + tot["cache_write"],
                "cached_tokens": tot["cached"], "output_tokens": tot["output"], "thinking_tokens": tot["thinking"],
                "cost_usd": round(cost, 5), "pause_ms": int(self.pause * 1000),
                "commands_file": os.path.basename(self.cmd_f), "transcript_file": os.path.basename(self.tr_f),
                "answer_file": os.path.basename(self.ans_f)}


# --------------------------------------------------------------------------- runs

def done_study(runs_root):
    out = set()
    for path in Path(runs_root).glob("*/sessions.csv"):
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                if row.get("label") == "study" and row.get("repeat"):
                    out.add((row["provider"], row["task"], row["repeat"]))
    return out


def make_plan(path, repeats, seed, tasks=DS.TASKS, providers=tuple(PINNED)):
    rows = [(p, t, r) for p in providers for t in tasks for r in range(1, repeats + 1)]
    random.Random(seed).shuffle(rows)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["plan_index", "provider", "task", "repeat", "seed"])
        for i, (p, t, r) in enumerate(rows, 1):
            w.writerow([i, p, t, r, seed])
    return len(rows)


def read_plan(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return [{"plan_index": r["plan_index"], "provider": r["provider"], "task": r["task"], "repeat": r["repeat"]}
                for r in csv.DictReader(fh)]


class Runner:
    def __init__(self, spec, label, items, runs_root, aws_path, keys=None, make_http=None, assume_fn=None,
                 budget=1.0, clock=time.monotonic, sleep=time.sleep, quota_path=None, log=print,
                 prompts_dir=PROMPTS, task_dir=TASK_PROMPTS):
        self.s, self.label, self.items, self.runs_root = spec, label, items, runs_root
        self.aws, self.keys, self.budget, self.clock, self.sleep, self.log = aws_path, keys, budget, clock, sleep, log
        self.make_http = make_http or (lambda provider: DS.default_http)
        self.assume_fn = assume_fn or (lambda: assume.assume(spec))
        self.quota_path = quota_path or os.path.join(runs_root, ".gemini_requests.json")
        self.prompts_dir, self.task_dir = Path(prompts_dir), Path(task_dir)

    def preflight(self):
        problems = []
        if self.label not in ("smoke", "pilot", "study"):
            problems.append("label must be smoke, pilot or study")
        if not self.aws or not os.path.exists(self.aws):
            problems.append("AWS CLI not found (install it or pass --aws)")
        done, seen = done_study(self.runs_root) if self.label == "study" else set(), set()
        for it in self.items:
            if it["provider"] not in PINNED or it["task"] not in DS.TASKS:
                problems.append(f"unknown model or task: {it}")
            key = (it["provider"], it["task"], str(it.get("repeat", "")))
            if self.label == "study":
                if not it.get("repeat"):
                    problems.append(f"{it}: study sessions come from a plan (with a repeat number)")
                elif key in done or key in seen:
                    problems.append(f"{'/'.join(key)}: already run as study data; each runs exactly once")
            seen.add(key)
        return problems

    def run(self):
        try:
            problems = self.preflight()
            prompts = load_agent_prompts(self.prompts_dir)
            tasks = DS.load_prompts(self.task_dir, sorted({i["task"] for i in self.items} & set(DS.TASKS)))
        except DS.Stop as e:
            problems = [str(e)]
        if problems:
            for p in problems:
                self.log(f"STOP: {p}")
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
            return self._run(prompts, tasks)
        finally:
            os.remove(lock)

    def cli_version(self):
        try:
            p = subprocess.run([self.aws, "--version"], capture_output=True, timeout=30,
                               env=assume.child_env({"AccessKeyId": "", "SecretAccessKey": "", "SessionToken": ""},
                                                    self.s["region"]))
            return (p.stdout or p.stderr).decode().split()[0]
        except Exception:
            return "unknown"

    def _run(self, prompts, tasks):
        stamp, n = f"{self.label}_{now().strftime('%Y%m%dT%H%M%SZ')}", 1
        run_id = stamp
        while os.path.exists(os.path.join(self.runs_root, run_id)):
            n += 1
            run_id = f"{stamp}_{n}"
        folder = os.path.join(self.runs_root, run_id)
        os.makedirs(folder)
        csv_path = os.path.join(folder, "sessions.csv")
        with open(csv_path, "w", newline="", encoding="utf-8") as fh:
            csv.DictWriter(fh, FIELDS).writeheader()
        cli, spent, days = self.cli_version(), 0.0, set()
        quota = GeminiQuota(self.quota_path)
        self.log(f"run {run_id}: {len(self.items)} session(s); AWS CLI {cli}; budget ${self.budget:.2f}")
        for idx, it in enumerate(self.items, 1):
            if spent >= self.budget:
                self.log(f"stopped before session {idx}: spent ${spent:.4f} of the ${self.budget:.2f} budget")
                break
            prov = it["provider"]
            if prov == "gemini" and quota.used_today() + GEMINI_SESSION_RESERVE > GEMINI_RPD:
                self.log(f"stopped before session {idx}: Gemini requests today {quota.used_today()}; a full session "
                         f"may not fit under {GEMINI_RPD} (resets at midnight Pacific time)")
                break
            try:
                key = (self.keys or {}).get(prov) or DS.load_key(AGENTS[prov].key_env)[0]
            except DS.Stop as e:
                self.log(f"STOP: {e}")
                break
            agent = AGENTS[prov](key, http=self.make_http(prov), sleep=self.sleep)
            creds, name, _acct = self.assume_fn()
            env = assume.child_env(creds, self.s["region"])
            env["AWS_PAGER"] = ""   # no pager without a terminal; same for humans' wrapper
            work = tempfile.mkdtemp(prefix="idp_agent_")   # empty working folder, also HOME (no ~/.aws/cli/alias)
            env["HOME"] = work
            base = f"{idx:02d}_{name[:8]}"
            task = tasks[it["task"]]
            t0, wall0 = now(), self.clock()
            sess = Session(agent, PINNED[prov], prompts, task_message(task["text"]), Tool(self.aws, env, cwd=work),
                           folder, base, clock=self.clock, sleep=self.sleep,
                           quota=quota if prov == "gemini" else None, log=self.log)
            try:
                res = sess.run()
            finally:
                left = sorted(str(x.relative_to(work)) for x in Path(work).rglob("*"))
                shutil.rmtree(work, ignore_errors=True)
            res["workdir_files"] = len(left)
            if left:
                sess.write(sess.tr_f, {"kind": "workdir", "files": left[:200]})
            t1, wall = now(), self.clock() - wall0
            days |= {t0.strftime("%Y/%m/%d"), t1.strftime("%Y/%m/%d")}
            spent += res["cost_usd"]
            row = dict(run_id=run_id, idx=idx, session_name=name, label=self.label, provider=prov, model=PINNED[prov],
                       task=it["task"], repeat=it.get("repeat", ""), plan_index=it.get("plan_index", ""), draft="",
                       started_utc=iso(t0), ended_utc=iso(t1), duration_ms=int(wall * 1000),
                       active_ms=int(wall * 1000) - res["pause_ms"], calls_file="", region=self.s["region"],
                       aws_cli=cli, python=platform.python_version(), harness=HARNESS_VERSION,
                       system_prompt_sha256=prompts["system_sha256"], tool_sha256=prompts["tool_sha256"],
                       task_prompt_sha256=task["sha256"], **res)
            with open(csv_path, "a", newline="", encoding="utf-8") as fh:
                csv.DictWriter(fh, FIELDS).writerow(row)
            self.log(f"  {idx:02d} {name[:8]} {prov}/{it['task']}: {res['status']}, {res['commands']} commands "
                     f"({res['rejected_locally']} rejected locally), prompt max {res['prompt_tokens_max']} tokens, "
                     f"${res['cost_usd']:.4f}, active {row['active_ms'] // 1000}s, paused {res['pause_ms'] // 1000}s")
            if res["status"] in ("api_error", "model_mismatch"):
                self.log(f"stopped: {res['status']} (see {row['transcript_file']})")
                break
        self.log(f"saved {folder} (private); spent about ${spent:.4f}")
        if days:   # same instruction as run_scripts.py
            self.log("CloudTrail delivers in about 5 to 15 minutes. Then sync only these days (WSL bash):")
            inc = " ".join(f'--include "*/{d}/*"' for d in sorted(days))
            self.log('ACCT=$(aws sts get-caller-identity --query Account --output text) && aws s3 sync '
                     f's3://idp-trail-logs-$ACCT/AWSLogs/$ACCT/CloudTrail/ ~/idp/trail_logs/ --exclude "*" {inc}')
        return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec")
    ap.add_argument("--label", choices=["smoke", "pilot", "study"])
    ap.add_argument("--pick", action="append", default=[], help="provider/Txx (smoke or pilot; repeatable)")
    ap.add_argument("--plan", help="plan CSV (study)")
    ap.add_argument("--count", type=int, default=1, help="how many pending plan rows to run")
    ap.add_argument("--make-plan", help="write a random session order to this CSV and stop (AG6)")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--seed", type=int)
    ap.add_argument("--runs", default=os.path.expanduser("~/idp/runs"))
    ap.add_argument("--aws", default=shutil.which("aws"))
    ap.add_argument("--budget", type=float, default=1.0, help="stop starting sessions after this many USD")
    a = ap.parse_args()
    if a.make_plan:
        if a.seed is None:
            sys.exit("--make-plan needs --seed (recorded in the plan)")
        print(f"wrote {make_plan(a.make_plan, a.repeats, a.seed)} rows to {a.make_plan}")
        return
    if not (a.spec and a.label):
        sys.exit("--spec and --label are required")
    with open(a.spec, encoding="utf-8") as fh:
        spec = yaml.safe_load(fh)
    if a.plan:
        done = done_study(a.runs)
        items = [r for r in read_plan(a.plan) if (r["provider"], r["task"], r["repeat"]) not in done][:a.count]
    else:
        items = []
        for p in a.pick:
            prov, _, task = p.partition("/")
            items.append({"provider": prov, "task": task})
    if not items:
        sys.exit("nothing to run")
    sys.exit(Runner(spec, a.label, items, a.runs, a.aws, budget=a.budget).run())


if __name__ == "__main__":
    main()
