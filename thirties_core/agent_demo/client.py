#!/usr/bin/env python3
"""The agent's command (the standard library only; it runs on the host, outside the app).

    thirties-tool                      list the verbs
    thirties-tool <verb> ['<json>']    run one: look, find, place, change, lists, undo, ... (or describe_state,
                                       query_state)

Each call goes to the running app over the socket beside bin/ (one JSON line each way). Every change goes through
the app's verbs, which report everything they touched and journal it, so `undo` (or /agent-undo) can take it back.
"""

import json
import os
import socket
import sys


def call(tool, args):
    path = os.environ.get("THIRTIES_SOCKET") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.sock")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(120)
            s.connect(path)
            s.sendall((json.dumps({"tool": tool, "args": args}) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        reply = json.loads(data.decode() or "{}")
    except (OSError, ValueError) as e:
        sys.exit(f"Thirties isn't answering ({e}). The app answers only while a turn is running.")
    text = reply.get("result", "")
    try:
        shown = json.loads(text)
    except ValueError:
        shown = None
    if isinstance(shown, dict) and isinstance(shown.get("tools"), str):  # bare: the verbs, as lines
        text = shown["tools"]
    print(text)
    return 1 if reply.get("error") else 0


def main():
    argv = sys.argv[1:]
    if not argv:
        return call("tools", {})
    try:
        args = json.loads(argv[1]) if len(argv) > 1 else {}
    except ValueError as e:
        sys.exit(f"The arguments aren't JSON ({e}). Usage: thirties-tool <verb> '<json>'")
    if not isinstance(args, dict):
        sys.exit("The arguments are one JSON object. Usage: thirties-tool <verb> '<json>'")
    return call(argv[0], args)


if __name__ == "__main__":
    sys.exit(main())
