import hashlib
import json
import re
from datetime import datetime, timezone


VERSION = 1
MAX_FRAME = 64 * 1024
KEY_NPM = "npm.require_resolves"
CHECK_MS = 10_000
MODES = ("observe", "suggest")
RESULTS = ("passes", "fails", "timeout", "environment_error", "unexecuted")


class RemError(Exception):
    def __init__(self, code, *, retryable=False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def json_text(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True, allow_nan=False)


def digest(value):
    return hashlib.sha256(json_text(value).encode("ascii")).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def identifier(value, code="BAD_REQUEST"):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", value):
        raise RemError(code)
    if re.match(r"(sk-|gh[pousr]_|github_pat_|AKIA|xox[baprs]-)", value):
        raise RemError(code)
    return value


def require_int(value, minimum, maximum, code="BAD_REQUEST"):
    if type(value) is not int or not minimum <= value <= maximum:
        raise RemError(code)
    return value


def require_bool(value, code="BAD_REQUEST"):
    if not isinstance(value, bool):
        raise RemError(code)
    return value


def ref_number(prefix, ref):
    if not isinstance(ref, str) or not re.fullmatch(re.escape(prefix) + r"[1-9][0-9]{0,17}", ref):
        raise RemError("BAD_REQUEST")
    return int(ref[len(prefix):])


def require_memory_mode(config):
    if config["isolated"] or config["mode"] == "observe":
        raise RemError("DENIED")


def scope_of(value):
    if (
        not isinstance(value, dict) or set(value) != {"module", "deps"}
        or value["module"] != "npm"
    ):
        raise RemError("BAD_SCOPE")
    module, deps = value["module"], value["deps"]
    if not isinstance(deps, str) or re.fullmatch(r"[0-9a-f]{64}", deps) is None:
        raise RemError("BAD_SCOPE")
    return module, deps


def scope_json(scope):
    return {"module": scope[0], "deps": scope[1]}


def evidence_id(row_id):
    return f"e{row_id:08d}"


def evidence_number(ref):
    if not isinstance(ref, str) or not re.fullmatch(r"e[0-9]{8,14}", ref):
        raise RemError("BAD_SCOPE")
    return int(ref[1:])


def clean_event(event):
    allowed = {
        "kind", "call_id", "action", "target", "scope", "source_id", "executed",
        "outcome", "eligible", "duration_ms",
    }
    if not isinstance(event, dict) or event.keys() - allowed:
        raise RemError("UNSAFE_EVENT")
    kind, action, target = event.get("kind"), event.get("action"), event.get("target")
    if kind not in ("start", "end") or action != "check" or target is not None:
        raise RemError("UNSAFE_EVENT")
    scope = scope_of(event.get("scope"))
    clean = {
        "kind": kind, "action": action, "target": target, "scope": scope_json(scope),
        "call_id": identifier(event.get("call_id"), "UNSAFE_EVENT"),
    }
    if kind == "start":
        if event.keys() - clean.keys():
            raise RemError("UNSAFE_EVENT")
        return clean
    clean.update(
        source_id=identifier(event["source_id"], "UNSAFE_EVENT") if "source_id" in event else None,
        outcome=event.get("outcome"),
        executed=require_bool(event.get("executed", False), "UNSAFE_EVENT"),
        eligible=require_bool(event.get("eligible", True), "UNSAFE_EVENT"),
        duration_ms=require_int(event.get("duration_ms", 0), 0, 3_600_000, "UNSAFE_EVENT"),
    )
    if clean["outcome"] not in RESULTS:
        raise RemError("UNSAFE_EVENT")
    return clean
