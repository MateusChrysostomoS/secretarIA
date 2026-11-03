"""Minimal webhook capture server for the Mercado Pago proof (TASK-074, Part 0). OWNER only.

    uv run python scripts/mp_capture_server.py --port 8766 --out capture.jsonl --fail-first 1

Appends one JSON line per POST: only `x-signature`, `x-request-id` and `content-type` are kept
(no Authorization, no cookies), plus the path, the query and the body. `--fail-first N` answers
500 to the first N deliveries of each `data.id`, which makes the provider RETRY: that is how the
proof observes whether a retry carries a new `ts` (gate G10).
"""

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

KEEP_HEADERS = ("x-signature", "x-request-id", "content-type")


def record_entry(path_and_query: str, headers, body: bytes, received_ms: int) -> dict:
    parsed = urlparse(path_and_query)
    query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
    try:
        parsed_body = json.loads(body)
    except ValueError:
        parsed_body = None
    return {
        "received_ms": received_ms,
        "path": parsed.path,
        "query": query,
        "headers": {key: headers.get(key) for key in KEEP_HEADERS if headers.get(key) is not None},
        "body": parsed_body,
    }


def make_handler(out_path: str, fail_first: int):
    seen: dict[str, int] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server API
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length)
            entry = record_entry(self.path, self.headers, body, int(time.time() * 1000))
            with open(out_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")
            key = entry["query"].get("data.id", "")
            seen[key] = seen.get(key, 0) + 1
            self.send_response(500 if seen[key] <= fail_first else 200)
            self.end_headers()

        def log_message(self, *args) -> None:  # keep the terminal free of request lines
            return

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--out", required=True)
    parser.add_argument("--fail-first", type=int, default=0)
    args = parser.parse_args()
    HTTPServer(("127.0.0.1", args.port), make_handler(args.out, args.fail_first)).serve_forever()


if __name__ == "__main__":
    main()
