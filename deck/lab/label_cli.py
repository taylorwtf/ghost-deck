#!/usr/bin/env python3
"""deck/lab/label_cli.py — Offline CLI to start/stop lab capture sessions and emit ground-truth labels."""

import argparse
import json
import os
import sys

if not __package__:
    _DECK_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _DECK_ROOT not in sys.path:
        sys.path.insert(0, _DECK_ROOT)
    from lab import DEFAULT_BOOT_ID_PATH, DEFAULT_LAB_DB  # type: ignore
    from lab.store import (  # type: ignore
        add_label_event,
        get_active_session,
        init_db,
        list_label_events,
        list_sessions,
        session_row_counts,
        start_session,
        stop_session,
    )
else:
    from . import DEFAULT_BOOT_ID_PATH, DEFAULT_LAB_DB
    from .store import (
        add_label_event,
        get_active_session,
        init_db,
        list_label_events,
        list_sessions,
        session_row_counts,
        start_session,
        stop_session,
    )


def build_parser():
    parser = argparse.ArgumentParser(
        description="Manage Ghost Deck lab capture sessions and ground-truth labels."
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("DECK_LAB_DB", DEFAULT_LAB_DB),
        help="Path to datasets.db (default: /root/deck/lab/datasets.db)",
    )
    parser.add_argument(
        "--boot-id-path",
        default=DEFAULT_BOOT_ID_PATH,
        help="Path to kernel boot_id file",
    )

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", help="Start a new capture session")
    p_start.add_argument("--name", required=True, help="Human-readable session name")
    p_start.add_argument("--session-id", default=None, help="Optional explicit session_id")
    p_start.add_argument("--operator", default=None, help="Operator codename")
    p_start.add_argument("--note", default=None, help="Session note")

    p_stop = sub.add_parser("stop", help="Stop the active or specified capture session")
    p_stop.add_argument("--session-id", default=None, help="Optional session_id to stop")

    p_label = sub.add_parser("label", help="Record an immutable ground-truth label event")
    p_label.add_argument("--session-id", default=None, help="Optional session_id (defaults to active)")
    p_label.add_argument("--room", default=None, help="Room label (e.g. kitchen, hallway)")
    p_label.add_argument("--activity", default=None, help="Activity label (e.g. walking, sitting)")
    p_label.add_argument("--boundary", default=None, help="Boundary marker (e.g. enter, exit, mark)")
    p_label.add_argument("--note", default=None, help="Operator note")

    p_status = sub.add_parser("status", help="Show active session status and row counts")
    p_status.add_argument("--session-id", default=None, help="Optional session_id")

    p_list = sub.add_parser("list", help="List recent capture sessions")
    p_list.add_argument("--limit", type=int, default=20)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    conn = init_db(args.db)
    try:
        if args.cmd == "start":
            sess = start_session(
                conn,
                name=args.name,
                operator=args.operator,
                note=args.note,
                session_id=args.session_id,
                boot_id_path=args.boot_id_path,
            )
            print(json.dumps({"ok": True, "session": sess}, sort_keys=True))
            return 0

        if args.cmd == "stop":
            sess = stop_session(
                conn,
                session_id=args.session_id,
                boot_id_path=args.boot_id_path,
            )
            print(json.dumps({"ok": True, "session": sess}, sort_keys=True))
            return 0

        if args.cmd == "label":
            ev = add_label_event(
                conn,
                session_id=args.session_id,
                room=args.room,
                activity=args.activity,
                boundary=args.boundary,
                note=args.note,
                source="cli",
                boot_id_path=args.boot_id_path,
            )
            print(json.dumps({"ok": True, "label": ev}, sort_keys=True))
            return 0

        if args.cmd == "status":
            active = get_active_session(conn)
            target_id = args.session_id or (active["session_id"] if active else None)
            out = {"ok": True, "active": active}
            if target_id:
                out["counts"] = session_row_counts(conn, target_id)
                out["labels"] = list_label_events(conn, target_id, limit=20)
            print(json.dumps(out, sort_keys=True))
            return 0

        if args.cmd == "list":
            print(json.dumps({"ok": True, "sessions": list_sessions(conn, limit=args.limit)}, sort_keys=True))
            return 0

    except (ValueError, RuntimeError, LookupError) as exc:
        print(json.dumps({"ok": False, "err": str(exc)}, sort_keys=True), file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
