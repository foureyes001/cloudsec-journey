#!/usr/bin/env python3
"""
Local call recorder for script sessions (OPEN-43, channels 1 and 3). The runner starts every script as
  python calltrace_run.py <script.py>
which adds three small hooks to botocore and then runs the script unchanged, as if it had been started directly
(__name__ == "__main__", sys.argv[0] and sys.path[0] as usual, same exit code). Each record goes to the
JSON-lines file named in IDP_CALL_LOG, with a nanosecond local timestamp (t_ns):
  call     a client method was called (service, operation, parameters)
  send     one HTTP request left the machine (each retry or redirect counts)
  end      the call finished: ok, aws_error (with the AWS error code) or local_error (e.g. ParamValidationError)
  missing  the script asked a client for an operation that does not exist (rejected locally; AWS never sees it)
Measurement only: how CloudTrail orders calls within a second, and which calls never reached AWS (finding 38).
Never used as features and never used to reorder CloudTrail events (finding 37).
If recording fails for any reason, the script still runs normally.
"""
import json
import os
import runpy
import sys
import threading
import time
from urllib.parse import urlsplit


def install(path):
    import botocore.client
    import botocore.endpoint
    import botocore.exceptions

    lock, state = threading.Lock(), threading.local()

    def write(rec):
        try:
            rec["t_ns"] = time.time_ns()
            with lock, open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        except Exception:
            pass

    orig_call = botocore.client.BaseClient._make_api_call
    orig_getattr = botocore.client.BaseClient.__getattr__
    orig_send = botocore.endpoint.Endpoint._send

    def _make_api_call(self, operation_name, api_params):
        svc = self.meta.service_model.service_name
        state.op = (svc, operation_name)
        write({"kind": "call", "service": svc, "op": operation_name, "params": api_params})
        try:
            resp = orig_call(self, operation_name, api_params)
        except botocore.exceptions.ClientError as e:
            write({"kind": "end", "service": svc, "op": operation_name, "outcome": "aws_error",
                   "code": e.response.get("Error", {}).get("Code", "")})
            raise
        except BaseException as e:
            write({"kind": "end", "service": svc, "op": operation_name, "outcome": "local_error", "code": type(e).__name__})
            raise
        finally:
            state.op = None
        write({"kind": "end", "service": svc, "op": operation_name, "outcome": "ok"})
        return resp

    def __getattr__(self, item):
        try:
            return orig_getattr(self, item)
        except AttributeError:
            if not item.startswith("_"):
                write({"kind": "missing", "service": self.meta.service_model.service_name, "op": item})
            raise

    def _send(self, request):
        op = getattr(state, "op", None) or ("", "")
        write({"kind": "send", "service": op[0], "op": op[1], "host": urlsplit(request.url).netloc})
        return orig_send(self, request)

    botocore.client.BaseClient._make_api_call = _make_api_call
    botocore.client.BaseClient.__getattr__ = __getattr__
    botocore.endpoint.Endpoint._send = _send


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: calltrace_run.py SCRIPT [ARGS...]")
    script = os.path.abspath(sys.argv[1])
    path = os.environ.get("IDP_CALL_LOG")
    if path:
        try:
            install(path)
        except Exception:
            pass
    sys.argv = [script] + sys.argv[2:]
    sys.path[0] = os.path.dirname(script)
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main()
