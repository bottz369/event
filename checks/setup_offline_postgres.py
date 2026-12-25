"""Start a new, disposable PostgreSQL cluster for verify.sh and artist checks.

Run from a clean worktree with the Bot Python, e.g.
    python checks/setup_offline_postgres.py --parent /tmp --bindir /path/to/pgsql/bin
Never reuses a cluster, a connection URL or existing secrets. Keep the printed
EVENT_APP_TEST_PG for the concurrency test. Stop with the printed pg_ctl command.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from unittest.mock import Mock
from urllib.parse import quote

import sqlalchemy as sa
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[1]
READONLY = ROOT / ".streamlit/secrets.readonly.toml"
READER = "event_app_readonly"
WRITER = "event_app_test_writer"
WRITE_DB = "event_app_artist_2025"
OWNER = "event_app_test_admin"
PREFIX = "event-pg-2025-"


def fixtures(db):
    """Two legacy grids, different row counts, unequal flyer scales and a hidden row."""
    font = "keifont.ttf"
    yield db.Asset(name="Keifont", asset_type="font", image_filename=font)
    yield db.SystemFontConfig(filename=font)
    # Two actual catalog pages for logos and backgrounds. The lazy cards use
    # thumbnail URLs only, so there is no object store or image download.
    for kind, count in [("logo", 13), ("background", 13), ("flyer", 1)]:
        for i in range(count):
            yield db.Asset(name=f"架空素材2025 {kind} {i}", asset_type=kind,
                           image_filename=f"fixture_2025_{kind}_{i}.png")
    for day, counts in [(11, "2,2"), (12, "3,1")]:
        names = [f"架空出演者{day}号{i}" for i in range(1, 6)]
        for name in names:
            yield db.Artist(name=name)
        # No grid_hidden key: old projects inherit visibility from timetable_rows.
        grid = dict(order=names[:4][::-1], row_counts_str=counts, cols=3, rows=2,
                    layout_mode="レンガ (サイズ統一)", alignment="中央揃え")
        flyer = dict(grid_scale_w=85, grid_scale_h=90, tt_scale_w=80, tt_scale_h=95)
        yield db.TimetableProject(
            title=f"架空検証公演{day}", event_date=f"2025-01-{day}", venue_name="架空会場",
            subtitle="", venue_url="", open_time="10:00", start_time="10:30",
            goods_start_offset=5, tickets_json="[]", free_text_json="[]", ticket_notes_json="[]",
            grid_order_json=json.dumps(grid, ensure_ascii=False), flyer_json=json.dumps(flyer),
            settings_json=json.dumps(dict(tt_font=font, grid_font=font, tt_columns=2)),
            rows=[db.TimetableRow(sort_order=i, artist_name=name, duration=20, adjustment=5,
                                  goods_start_time="", goods_duration=60, place="ABCDE"[i],
                                  add_goods_start_time="", add_goods_place="", is_hidden=i == 4)
                  for i, name in enumerate(names)],
        )


def socket_engine(home, port, user, database):
    # libpq uses a private Unix socket. No DSN, host address or service from the caller.
    if any(k in os.environ for k in ("PGSERVICE", "PGHOSTADDR", "PGOPTIONS")):
        raise RuntimeError("Remove libpq overrides before running the isolated checks")
    return sa.create_engine("postgresql+psycopg2://", hide_parameters=True, connect_args=dict(
        host=str(home), port=port, dbname=database, user=user, sslmode="disable",
        passfile=str(home / "no-pgpass"), connect_timeout=4, options="-c statement_timeout=20000",
    ))


def writer_engine(directory):
    """Fail closed before any test writes, including on every new pooled connection."""
    home = Path(directory).resolve(strict=True)
    info = home.stat()
    if (not re.fullmatch(PREFIX + r"[a-z0-9_]{8}", home.name)
            or info.st_uid != os.getuid() or info.st_mode & 0o077
            or "," in str(home) or (home / "data").is_symlink()):
        raise RuntimeError("Not a private checks cluster")
    marker = (home / "cluster-id").read_text().strip()
    pid = (home / "data/postmaster.pid").read_text().splitlines()
    if (not re.fullmatch(r"event_app_2025_[a-f0-9]{32}", marker)
            or Path(pid[1]) != home / "data" or pid[4] != str(home)
            or not (home / f".s.PGSQL.{int(pid[3])}").is_socket()):
        raise RuntimeError("Missing local checks server")
    engine = socket_engine(home, int(pid[3]), WRITER, WRITE_DB)

    @sa.event.listens_for(engine, "connect")
    def check_server(conn, _):
        with conn.cursor() as cur:
            cur.execute("""SELECT current_user, current_database(), current_setting('cluster_name'),
                          inet_server_addr() IS NULL, current_setting('is_superuser')""")
            if cur.fetchone() != (WRITER, WRITE_DB, marker, True, "off"):
                raise RuntimeError("Wrong PostgreSQL server or role")
        conn.rollback()

    return engine


def seed(home, port, password):
    # Import the actual ORM metadata without importing Streamlit or creating a Storage client.
    sys.path.insert(0, str(ROOT))
    sys.modules["streamlit"] = None
    import supabase
    supabase.create_client = Mock()
    os.environ.update(SUPABASE_DB_URL="postgresql://127.0.0.1:1/unused",
                      SUPABASE_URL="http://127.0.0.1:1", SUPABASE_KEY="offline")
    import database as db

    admin = socket_engine(home, port, OWNER, "postgres")
    with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        c.exec_driver_sql("SET password_encryption = 'scram-sha-256'")
        c.exec_driver_sql(f"CREATE ROLE {READER} LOGIN PASSWORD %s", (password,))
        c.exec_driver_sql(f"ALTER ROLE {READER} SET default_transaction_read_only = on")
        c.exec_driver_sql(f"CREATE ROLE {WRITER} LOGIN")
        for name in (READER, WRITE_DB):
            c.exec_driver_sql(f"CREATE DATABASE {name}")
    admin.dispose()
    for name in (READER, WRITE_DB):
        engine = socket_engine(home, port, OWNER, name)
        with engine.begin() as c:
            db.Base.metadata.create_all(c)
            c.exec_driver_sql("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            if name == READER:
                with Session(c) as session:
                    session.add_all(fixtures(db))
                    session.commit()
                c.exec_driver_sql(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {READER}")
            else:
                c.exec_driver_sql(f"GRANT SELECT, INSERT ON artists, projects_v4 TO {WRITER}")
                c.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE ON timetable_rows TO {WRITER}")
                c.exec_driver_sql(f"GRANT UPDATE ON projects_v4 TO {WRITER}")
                c.exec_driver_sql(f"GRANT UPDATE (image_filename) ON artists TO {WRITER}")
                c.exec_driver_sql(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {WRITER}")
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bindir", type=Path, help="directory containing postgres, initdb, pg_ctl")
    parser.add_argument("--parent", type=Path, default=Path("/tmp"))
    parser.add_argument("--stage", action="store_true",
                        help="Leave the generated TOML in the new cluster directory for a later switch")
    args = parser.parse_args()
    executable = shutil.which("postgres") or shutil.which("initdb")
    if not args.bindir and not executable:
        parser.error("Supply a complete local PostgreSQL server with --bindir.")
    bindir = (args.bindir or Path(executable).parent).resolve()
    for program in ("postgres", "initdb", "pg_ctl"):
        if not os.access(bindir / program, os.X_OK):
            parser.error(f"{bindir / program} missing. Supply a complete local server with --bindir.")
    if (Path.cwd().resolve() != ROOT or READONLY.parent.is_symlink()
            or (not args.stage and os.path.lexists(READONLY))
            or os.path.lexists(READONLY.with_name("secrets.toml"))):
        parser.error("Use a clean worktree without existing secrets")
    subprocess.run(["git", "check-ignore", "-q", str(READONLY)], cwd=ROOT, check=True)
    os.umask(0o077)
    home = Path(tempfile.mkdtemp(prefix=PREFIX, dir=args.parent.resolve()))
    if len(os.fsencode(home)) > 79 or any(ch in str(home) for ch in "',\\\n"):
        parser.error("Use a short, simple parent path for the private Unix socket")
    data = home / "data"
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    env = dict(HOME=str(home), PATH=os.environ["PATH"], LC_ALL="C")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    marker = "event_app_2025_" + secrets.token_hex(16)
    (home / "cluster-id").write_text(marker)
    subprocess.run([bindir / "initdb", "-D", data, "-U", OWNER, "--no-locale", "-E", "UTF8",
                    "--auth-local=trust", "--auth-host=reject"], env=env, check=True)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3",
                    "-subj", "/CN=127.0.0.1", "-keyout", data / "server.key",
                    "-out", data / "server.crt"], env=env, check=True, stderr=subprocess.PIPE)
    (data / "pg_hba.conf").write_text(
        f"local all {OWNER} trust\nlocal {WRITE_DB} {WRITER} trust\n"
        f"hostssl {READER} {READER} 127.0.0.1/32 scram-sha-256\n")
    with (data / "postgresql.conf").open("a") as config:
        config.write(f"\nlisten_addresses = '127.0.0.1'\nport = {port}\nssl = on\n"
                     f"unix_socket_directories = '{home}'\ncluster_name = '{marker}'\n")
    ctl = [str(bindir / "pg_ctl"), "-D", str(data), "-w"]
    stop = ctl + ["-m", "fast", "stop"]
    subprocess.run(ctl + ["-l", str(home / "postgres.log"), "start"], env=env, check=True)
    try:
        password = secrets.token_hex(24)
        seed(home, port, password)
        writer = writer_engine(home)
        with writer.connect() as c:
            c.exec_driver_sql("SELECT 1")
        writer.dispose()
        cert = quote(str(data / "server.crt"))
        output = home / READONLY.name if args.stage else READONLY
        with output.open("x") as f:
            f.write(f'[supabase]\nDB_URL = "postgresql://{READER}:{password}@127.0.0.1:{port}/{READER}?sslrootcert={cert}"\n'
                    'URL = "http://127.0.0.1:1"\nKEY = "offline"\n')
    except BaseException:
        subprocess.run(stop, env=env, check=True)
        raise
    if args.stage:
        print("Staged:", output)
    print("export EVENT_APP_TEST_PG=" + shlex.quote(str(home)))
    print("# Stop after verification\n" + shlex.join(stop))


if __name__ == "__main__":
    main()
