import argparse
import json
import sqlite3
import sys
from pathlib import Path

from .domain import MAX_FRAME, VERSION, RemError, identifier, json_text
from .engine import Engine


def error_response(request_id, code, retryable=False):
    return {
        "v": VERSION,
        "request_id": request_id,
        "ok": False,
        "error": {"code": code, "retryable": retryable},
    }


def handle(engine, frame):
    request_id = None
    try:
        request = json.loads(frame.decode("utf-8"))
        if isinstance(request, dict):
            try:
                request_id = identifier(request.get("request_id"))
            except RemError:
                pass
        data = engine.dispatch(request)
        return {"v": VERSION, "request_id": request_id, "ok": True, "data": data}
    except RemError as error:
        return error_response(request_id, error.code, error.retryable)
    except (UnicodeError, ValueError, KeyError, TypeError, RecursionError):
        return error_response(request_id, "BAD_REQUEST")
    except sqlite3.OperationalError as error:
        busy_codes = (sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY)
        if getattr(error, "sqlite_errorcode", None) in busy_codes:
            return error_response(request_id, "TIMEOUT", True)
        print("REM store unavailable", file=sys.stderr)
        return error_response(request_id, "STORE_UNAVAILABLE", True)
    except (OSError, sqlite3.Error):
        print("REM store unavailable", file=sys.stderr)
        return error_response(request_id, "STORE_UNAVAILABLE", True)


def serve(engine, reader, writer):
    while frame := reader.readline(MAX_FRAME + 1):
        oversized = len(frame) > MAX_FRAME
        if oversized:
            while frame and not frame.endswith(b"\n"):
                frame = reader.readline(MAX_FRAME + 1)
            response = error_response(None, "FRAME_TOO_LARGE")
        elif not frame.endswith(b"\n"):
            response = error_response(None, "BAD_REQUEST")
        else:
            response = handle(engine, frame)
        output = (json_text(response) + "\n").encode("ascii")
        if len(output) > MAX_FRAME:
            response = error_response(response["request_id"], "FRAME_TOO_LARGE")
            output = (json_text(response) + "\n").encode("ascii")
        writer.write(output)
        writer.flush()


def main():
    parser = argparse.ArgumentParser(description="REM local JSONL memory engine")
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()
    engine = Engine(args.data_dir)
    try:
        serve(engine, sys.stdin.buffer, sys.stdout.buffer)
    finally:
        if engine.store:
            engine.store.db.close()


if __name__ == "__main__":
    main()
