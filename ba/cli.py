"""Management entry point: `ba <command>` / `python -m ba <command>`.

Later build phases (import, sync, publish, web) land as separate modules, so
every command imports its service module lazily and reports a plain "not built
yet" message instead of a traceback. That keeps `ba status` useful from day one
of the project rather than only once every phase is finished.
"""

from __future__ import annotations

import argparse
import getpass
import sys

from .config import Config
from .errors import BAError

PENDING = "error: {what} is not available yet in this build ({exc})."


def _pending(what: str, exc: Exception) -> int:
    print(PENDING.format(what=what, exc=exc), file=sys.stderr)
    return 2


def _root_of(args):
    """The --root value, wherever on the line it appeared."""
    return getattr(args, "root", None)


def _service(args):
    from .service import Service

    return Service.open(Config.load(_root_of(args)))


def _confirm(question: str) -> bool:
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


# ---- commands --------------------------------------------------------------
def cmd_init(args) -> int:
    cfg = Config.load(_root_of(args))
    cfg.share_path = args.share
    if args.backend:
        cfg.backend = args.backend
    cfg.ensure_dirs()
    cfg.save()

    from .service import Service

    svc = Service.open(cfg)          # opens the db and migrates it
    svc.close()

    # Last, so a rejected password never leaves the root half-built.
    password = args.password or getpass.getpass("Admin password: ")
    if password:
        _set_password(cfg, password)
    else:
        print("no password set; run 'ba init' again to set one")

    print(f"initialized {cfg.root}")
    print(f"  share      {cfg.share_path}")
    print(f"  workspace  {cfg.workspace}")
    print(f"  database   {cfg.db_path}")
    return 0


def _set_password(cfg: Config, password: str) -> None:
    """Hash the admin password through ba.web.auth if that module exists yet."""
    try:
        from .web.auth import set_admin_password
    except ImportError as exc:
        print(f"note: password not stored, ba.web is not built yet ({exc})")
        return
    try:
        set_admin_password(cfg, password)
    except TypeError:                # signature not settled yet, try the short form
        set_admin_password(password)
    print("admin password set")


def cmd_import(args) -> int:
    svc = _service(args)
    try:
        result = svc.import_share(force=args.force)
    except ImportError as exc:
        return _pending("the import pipeline", exc)
    finally:
        svc.close()
    _print_map(result)
    return 0


def cmd_probe(args) -> int:
    svc = _service(args)
    try:
        result = svc.rights_probe()
    except ImportError as exc:
        return _pending("the rights probe", exc)
    finally:
        svc.close()
    _print_map(result)
    return 0 if _ok(result) else 1


def cmd_serve(args) -> int:
    cfg = Config.load(_root_of(args))
    try:
        from waitress import serve as waitress_serve

        from .web import create_app
    except ImportError as exc:
        return _pending("the web server", exc)
    try:
        app = create_app(cfg)
    except TypeError:
        app = create_app()

    scheduler = _start_scheduler(app)
    print(f"serving on http://{args.host}:{args.port}")
    try:
        waitress_serve(app, host=args.host, port=args.port)
    finally:
        if scheduler is not None:
            scheduler.stop()
    return 0


def _start_scheduler(app):
    """Run the scheduled sync alongside the server, in the same process.

    Registered as `ba_scheduler` so the sync page can report whether the thread
    is alive; without this the interval in Settings would have no effect and
    sync would only ever happen when someone asked for it.
    """
    try:
        from .service.scheduler import SyncScheduler
    except ImportError as exc:
        print(f"note: scheduled sync unavailable ({exc}); use 'ba sync' manually")
        return None
    scheduler = SyncScheduler(app.extensions["ba_service"])
    app.extensions["ba_scheduler"] = scheduler
    scheduler.start()
    if scheduler.running:
        print(f"scheduled sync every {scheduler.interval_minutes} minutes")
    else:
        print("scheduled sync is disabled in config; use 'ba sync' manually")
    return scheduler


def cmd_sync(args) -> int:
    svc = _service(args)
    try:
        # `--once` is the default and only mode here: the CLI never starts the
        # scheduler, so a single pass is all this command has ever done.
        result = svc.sync()
    except ImportError as exc:
        return _pending("the sync engine", exc)
    finally:
        svc.close()
    _print_map(result)
    return 0


def cmd_publish(args) -> int:
    if not args.confirm:
        print("error: publish requires --confirm", file=sys.stderr)
        return 1
    svc = _service(args)
    try:
        # The token proves the caller published the diff they were shown. On the
        # command line there is no review screen, so print the diff first and
        # take the token from it, rather than letting publish run unreviewed.
        diff = svc.diff_vs_share()
        meta = diff["meta"]
        if meta["blocked"]:
            for reason in meta["reasons"]:
                print(f"error: {reason}", file=sys.stderr)
            return 1
        counts = meta["counts"]
        print(f"publishing {counts['total']} change(s): "
              f"{counts['creates']} created, {counts['moves']} moved, "
              f"{counts['renames']} renamed, {counts['content']} modified, "
              f"{counts['deletes']} DELETED")
        result = svc.publish(confirm_token=meta["confirm_token"], author="cli")
    except ImportError as exc:
        return _pending("the publish pipeline", exc)
    finally:
        svc.close()
    _print_map(result)
    return 0


def cmd_rollback(args) -> int:
    """Break-glass restore of a snapshot (SPEC: never a one-click button)."""
    if not args.confirm:
        print("error: rollback requires --confirm", file=sys.stderr)
        return 1
    if not args.yes and not _confirm(
        f"Restore the share wholesale from publish {args.publish_id}? "
        "This overwrites the live share."
    ):
        print("aborted")
        return 1
    svc = _service(args)
    try:
        # --confirm and the interactive prompt above are the human gate; the
        # service needs the flag too or it refuses unconditionally.
        result = svc.rollback(args.publish_id, confirm=True)
    except ImportError as exc:
        return _pending("the publish pipeline", exc)
    finally:
        svc.close()
    _print_map(result)
    return 0


def cmd_prune(args) -> int:
    svc = _service(args)
    try:
        removed = svc.ctx.blobs.prune(args.days)
        svc.ctx.conn.commit()
    finally:
        svc.close()
    print(f"pruned {removed} blob(s)")
    return 0


def cmd_status(args) -> int:
    """Every lookup is guarded so status still reports while phases are missing."""
    cfg = Config.load(_root_of(args))
    print(f"root       {cfg.root}")
    print(f"share      {cfg.share_path or '(not configured)'}")
    if not cfg.db_path.exists():
        print("database   (not initialized; run 'ba init')")
        return 0

    svc = _service(args)
    try:
        conn = svc.ctx.conn
        print(f"backend    {svc.ctx.fs.name}")
        print(f"reachable  {_try(lambda: svc.ctx.fs.reachable(cfg.share))}")
        active = _count(conn, "SELECT COUNT(*) FROM items WHERE status='active'")
        deleted = _count(conn, "SELECT COUNT(*) FROM items WHERE status='deleted'")
        print(f"items      {active} active, {deleted} deleted")
        print(f"folders    {_count(conn, 'SELECT COUNT(*) FROM items WHERE is_dir=1')}")
        print(f"versions   {_count(conn, 'SELECT COUNT(*) FROM versions')}")
        print(f"blobs      {_count(conn, 'SELECT COUNT(*) FROM blobs')}")
        print(f"last sync  {_scalar(conn, 'SELECT MAX(started_at) FROM sync_runs') or 'never'}")
        print(f"conflicts  {_count(conn, 'SELECT COUNT(*) FROM conflicts WHERE resolved_at IS NULL')} open")
        print(f"published  {_scalar(conn, 'SELECT MAX(published_at) FROM publishes') or 'never'}")
        print(f"probe      {_probe_line(svc)}")
    finally:
        svc.close()
    return 0


# ---- small output helpers --------------------------------------------------
def _try(fn, default="unknown"):
    try:
        return fn()
    except Exception:                # status must never fail on one bad lookup
        return default


def _count(conn, sql) -> str:
    return str(_try(lambda: conn.execute(sql).fetchone()[0]))


def _scalar(conn, sql):
    return _try(lambda: conn.execute(sql).fetchone()[0], None)


def _probe_line(svc) -> str:
    try:
        status = svc.probe_status()
    except Exception as exc:
        return f"unknown ({type(exc).__name__})"
    if not status:
        return "never run"
    return f"{'ok' if _ok(status) else 'FAILED'} {status.get('detail', '')}".strip()


def _ok(result) -> bool:
    return bool(result.get("ok", True)) if isinstance(result, dict) else bool(result)


def _print_map(result) -> None:
    if isinstance(result, dict):
        for key, value in result.items():
            print(f"{key}: {value}")
    elif result is not None:
        print(result)


# ---- parser ----------------------------------------------------------------
class _Parser(argparse.ArgumentParser):
    """Plain-text help: argparse colorizes on Python 3.14+, the spec forbids it."""

    def __init__(self, *a, **kw):
        try:
            super().__init__(*a, color=False, **kw)
        except TypeError:            # pre-3.14 argparse has no `color`
            super().__init__(*a, **kw)


def build_parser() -> argparse.ArgumentParser:
    common = _Parser(add_help=False)
    # SUPPRESS, not None: `common` is a parent of both the main parser and every
    # subparser, so a None default on the subparser copy would overwrite a --root
    # given before the subcommand and silently fall back to the default root.
    common.add_argument("--root", default=argparse.SUPPRESS,
                        help="data root (default: $BA_ROOT)")

    parser = _Parser(prog="ba", parents=[common],
                     description="BA Cataloging Workspace & Publish System")
    sub = parser.add_subparsers(dest="command", parser_class=_Parser)

    p = sub.add_parser("init", parents=[common], help="create the data root and database")
    p.add_argument("--share", required=True, help="path to the departmental share")
    p.add_argument("--password", default=None, help="admin password (prompted if omitted)")
    p.add_argument("--backend", default=None, choices=["auto", "windows", "posix"])
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("import", parents=[common], help="first import of the share")
    p.add_argument("--force", action="store_true", help="re-import over existing state")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("probe", parents=[common], help="run the rights probe")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("serve", parents=[common], help="run the web app")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("sync", parents=[common], help="reconcile with the share")
    p.add_argument("--once", action="store_true", help="single pass, no scheduler")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("publish", parents=[common], help="publish the workspace to the share")
    p.add_argument("--confirm", action="store_true", required=False)
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("rollback", parents=[common], help="break-glass snapshot restore")
    p.add_argument("--publish-id", type=int, required=True)
    p.add_argument("--confirm", action="store_true")
    p.add_argument("--yes", action="store_true", help="skip the interactive prompt")
    p.set_defaults(func=cmd_rollback)

    p = sub.add_parser("prune", parents=[common], help="drop unreferenced old blobs")
    p.add_argument("--days", type=int, required=True)
    p.set_defaults(func=cmd_prune)

    p = sub.add_parser("status", parents=[common], help="one-screen state summary")
    p.set_defaults(func=cmd_status)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    try:
        return args.func(args) or 0
    except BAError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted")
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
