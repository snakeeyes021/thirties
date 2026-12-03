#!/usr/bin/env python3
"""The agent's two commands, one file (the standard library only; it runs on the host, outside the app).

    thirties-tool                      list the app's tools
    thirties-tool <name> ['<json>']    run one (read_lists, read_plan, set_plan, ...)
    thirties-write add <note> <text> [--after N] [--nested] [--bullet]
    thirties-write tick|untick|remove <note> <line> [--expect TEXT]
    thirties-write edit <note> <line> <text> [--expect TEXT]
    thirties-write --op '<json>'       one of the app's own change kinds, as the writer takes it

Each call goes to the running app over the socket beside bin/ (one JSON line each way). Changes to the lists land
through the app's writer and are journaled, so /agent-undo can take the last one back.
"""

import json
import os
import socket
import sys

VERBS = {"add": "add_line", "tick": "tick_line", "untick": "untick_line", "edit": "edit_line", "remove": "remove_line"}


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
    print(reply.get("result", ""))
    return 1 if reply.get("error") else 0


def option(rest, flag):
    """Take ``flag VALUE`` out of the arguments; the value, or None."""
    if flag in rest:
        i = rest.index(flag)
        value = rest[i + 1] if i + 1 < len(rest) else sys.exit(f"{flag} needs a value")
        del rest[i:i + 2]
        return value
    return None


def write(argv):
    if argv[:1] == ["--op"] and len(argv) == 2:
        return call("op", {"op": json.loads(argv[1])})
    if not argv or argv[0] not in VERBS:
        sys.exit(__doc__)
    verb, rest = argv[0], list(argv[1:])
    args = {}
    expect, after = option(rest, "--expect"), option(rest, "--after")
    if expect is not None:
        args["expect"] = expect
    if verb == "add":
        if after is not None:
            args["after_line"] = int(after)
        for flag, key, value in (("--nested", "nested", True), ("--bullet", "checkbox", False)):
            if flag in rest:
                rest.remove(flag)
                args[key] = value
    fields = {"add": ("note", "text"), "edit": ("note", "line", "text")}.get(verb, ("note", "line"))
    if len(rest) != len(fields):
        sys.exit(__doc__)
    args.update(dict(zip(fields, rest)))
    if "line" in args:
        args["line"] = int(args["line"])
    return call(VERBS[verb], args)


def main():
    argv = sys.argv[1:]
    if os.path.basename(sys.argv[0]).endswith("write"):
        return write(argv)
    if not argv:
        return call("tools", {})
    return call(argv[0], json.loads(argv[1]) if len(argv) > 1 else {})


if __name__ == "__main__":
    sys.exit(main())
