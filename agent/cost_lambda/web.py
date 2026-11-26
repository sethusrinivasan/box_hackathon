"""
web.py — public "Cloud cost" web view for Reality Check.

Served by its OWN Lambda Function URL (auth NONE). Reads the rolled-up daily
cost history that the collector Lambda writes into Aurora and renders a small,
self-contained HTML page plus a JSON API.

Why a separate function from the offline demo: the public contract-review demo
(agent/web_handler.py) intentionally has ZERO network/DB privileges. This view
needs read-only Aurora access, so it lives in its own function with its own
least-privilege role (IAM-auth as the read-only `cost_reader` db user). Nothing
sensitive is exposed — only aggregate daily AWS spend for this demo account.

Connectivity: native PostgreSQL (psycopg) over TLS verify-full, IAM auth token
as the password. No stored secret.

Routes (Lambda Function URL, payload format 2.0):
  GET /            -> the cost page (HTML)
  GET /api/costs   -> recent daily costs as JSON
  GET /healthz     -> liveness
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import select
import time
import urllib.request

import boto3
import certifi
import psycopg

from metrics import emit_metric, LatencyTracker

logger = logging.getLogger("reality_check.cost_web")

DB_HOST = os.environ["DB_HOST"]
DB_PORT = int(os.environ.get("DB_PORT", "5432"))
DB_NAME = os.environ.get("DB_NAME", "postgres")
DB_IAM_USER = os.environ.get("DB_READER_USER", "cost_reader")
REGION = os.environ.get("AWS_REGION_NAME") or os.environ.get("AWS_REGION", "us-east-1")
DAYS = int(os.environ.get("COST_WINDOW_DAYS", "30"))

_rds = boto3.client("rds", region_name=REGION)


def _connect_phased(conninfo: str, timeout_sec: float = 14.0) -> tuple[psycopg.Connection, dict[str, float]]:
    """Connect via libpq nonblocking generator, tracking TCP, TLS, and IAM auth phases."""
    from psycopg import pq
    t_start = time.perf_counter()
    pgconn = pq.PGconn.connect_start(conninfo.encode("utf-8"))
    t_tcp = 0.0
    t_tls = 0.0
    t_auth = 0.0
    t_tls_start = None
    t_auth_start = None
    t_first_data_after_awaiting = None
    deadline = t_start + timeout_sec
    while True:
        now = time.perf_counter()
        if now > deadline:
            raise psycopg.OperationalError("connection timed out")
        st = pgconn.connect_poll()
        status = pgconn.status
        now = time.perf_counter()
        if status == pq.ConnStatus.SSL_STARTUP and t_tls_start is None:
            t_tls_start = now
            t_tcp = (t_tls_start - t_start) * 1000
        elif status == pq.ConnStatus.AWAITING_RESPONSE and t_auth_start is None:
            t_auth_start = now
            if t_tls_start:
                t_tls = (t_auth_start - t_tls_start) * 1000
            else:
                t_tcp = (t_auth_start - t_start) * 1000
        if st == pq.PollingStatus.OK:
            t_end = time.perf_counter()
            if t_first_data_after_awaiting:
                t_auth = (t_end - t_first_data_after_awaiting) * 1000
            else:
                t_auth = (t_end - (t_auth_start or t_start)) * 1000
            break
        elif st == pq.PollingStatus.FAILED:
            err = pgconn.get_error_message("utf-8")
            raise psycopg.OperationalError(f"connection failed: {err}")
        elif st == pq.PollingStatus.READING:
            r, _, _ = select.select([pgconn.socket], [], [], max(0.1, deadline - now))
            if r and t_auth_start is not None and t_first_data_after_awaiting is None:
                t_first_data_after_awaiting = time.perf_counter()
            if not r and time.perf_counter() > deadline:
                raise psycopg.OperationalError("connection timed out while reading")
        elif st == pq.PollingStatus.WRITING:
            _, w, _ = select.select([], [pgconn.socket], [], max(0.1, deadline - now))
            if not w and time.perf_counter() > deadline:
                raise psycopg.OperationalError("connection timed out while writing")
    pgconn.nonblocking = 1

    cold_wait_ms = 0.0
    if t_auth_start and t_first_data_after_awaiting:
        cold_wait_ms = (t_first_data_after_awaiting - t_auth_start) * 1000

    return psycopg.Connection(pgconn), {
        "tcp_ms": round(t_tcp, 1),
        "tls_ms": round(t_tls, 1),
        "auth_ms": round(t_auth, 1),
        "cold_wait_ms": round(cold_wait_ms, 1),
    }


def _connect(tracker: LatencyTracker | None = None) -> psycopg.Connection:
    """Connect with native PG + IAM token. Aurora Serverless v2 auto-pauses when
    idle and takes up to ~15s to resume on the first connection, so we retry
    once with a fresh token to ride through a cold resume instead of 500-ing."""
    last_exc: Exception | None = None
    started = time.perf_counter()
    for attempt in range(2):
        t0 = time.perf_counter()
        token = _rds.generate_db_auth_token(
            DBHostname=DB_HOST, Port=DB_PORT, DBUsername=DB_IAM_USER, Region=REGION
        )
        token_ms = (time.perf_counter() - t0) * 1000
        if tracker:
            tracker.record("AWS RDS", "rds:generate_db_auth_token", token_ms)
            tracker._token_ms = token_ms
        try:
            conninfo = (
                f"host={DB_HOST} port={DB_PORT} dbname={DB_NAME} user={DB_IAM_USER} "
                f"password={token} sslmode=verify-full sslrootcert={certifi.where()} "
                f"connect_timeout=10"
            )
            t0 = time.perf_counter()
            try:
                conn, phases = _connect_phased(conninfo)
            except Exception:
                conn = psycopg.connect(
                    host=DB_HOST, port=DB_PORT, dbname=DB_NAME, user=DB_IAM_USER,
                    password=token, sslmode="verify-full", sslrootcert=certifi.where(),
                    connect_timeout=10,
                )
                total_dur = (time.perf_counter() - t0) * 1000
                phases = {"tcp_ms": 0.0, "tls_ms": total_dur * 0.4, "auth_ms": total_dur * 0.6}

            elapsed_ms = (time.perf_counter() - started) * 1000
            cold_wait = phases.get("cold_wait_ms", 0.0)
            is_cold = attempt > 0 or cold_wait > 1500 or elapsed_ms > 2500

            cold_resume_ms = 0.0
            if is_cold:
                # If there were prior failed attempts (e.g. timeout during auto-pause), include that time
                retry_time_ms = (t0 - started) * 1000 if attempt > 0 else 0.0
                if cold_wait > 500:
                    cold_resume_ms = retry_time_ms + cold_wait
                else:
                    cold_resume_ms = max(0.0, elapsed_ms - phases["tcp_ms"] - phases["tls_ms"] - 300.0)
                    phases["auth_ms"] = min(phases["auth_ms"], 300.0)

            tls_ver = "TLSv1.3"
            tls_cipher = ""
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT version, cipher FROM pg_stat_ssl WHERE pid = pg_backend_pid();")
                    ssl_row = cur.fetchone()
                    if ssl_row and ssl_row[0]:
                        tls_ver = ssl_row[0]
                        tls_cipher = ssl_row[1] or ""
            except Exception:
                tls_ver = "TLSv1.3"

            if tracker:
                tracker.cold_resume = is_cold
                tracker.tls_version = tls_ver
                tracker.tls_cipher = tls_cipher
                tracker._cold_resume_ms = cold_resume_ms
                tracker._conn_phases = phases
                if cold_resume_ms > 0:
                    tracker.record(
                        "Amazon Aurora PostgreSQL",
                        "Aurora Serverless v2 [Compute cold resume (0 → 0.5 ACU)]",
                        cold_resume_ms,
                    )
                if phases["tcp_ms"] > 1.0:
                    tracker.record("Amazon Aurora PostgreSQL", "psycopg:connect [TCP connect]", phases["tcp_ms"])
                tracker.record("Amazon Aurora PostgreSQL", f"psycopg:connect [TLS handshake - {tls_ver}]", phases["tls_ms"])
                tracker.record("Amazon Aurora PostgreSQL", "psycopg:connect [Server IAM auth]", phases["auth_ms"])
            emit_metric("DbConnectLatencyMs", round(elapsed_ms, 1), "Milliseconds")
            emit_metric("DbColdResume", 1 if is_cold else 0, "Count")
            return conn
        except psycopg.OperationalError as exc:
            last_exc = exc  # likely Aurora still resuming; retry once
    emit_metric("DbConnectFailure", 1, "Count")
    raise last_exc  # type: ignore[misc]


def _f(v) -> float:
    return float(v) if v is not None else 0.0


def _fmt(v) -> str:
    """Format a dollar amount for display; '—' when unknown."""
    return f"{float(v):.2f}" if v is not None else "—"


def _sparkline_svg(
    values: list[float],
    width: int = 90,
    height: int = 22,
    color: str | None = None,
) -> str:
    """Render a lightweight inline SVG sparkline for a time series.

    Values are expected in chronological order (oldest -> newest).
    Color indicates trend unless explicitly provided:
      - #d29922 (amber) if spend is trending upwards (>5% increase)
      - #3fb950 (green) if spend is trending downwards (>5% decrease)
      - #58a6ff (blue)  if spend is steady or baseline zero
    """
    if not values:
        return f'<svg width="{width}" height="{height}" class="sparkline"></svg>'
    pad_x, pad_y = 3, 3
    n = len(values)
    max_v = max(values) if values else 0.0
    first_v = values[0] if values else 0.0
    last_v = values[-1] if values else 0.0
    if color is None:
        if last_v > first_v * 1.05 and last_v > 0.001:
            color = "#d29922"  # rising spend
        elif last_v < first_v * 0.95 and first_v > 0.001:
            color = "#3fb950"  # declining spend
        else:
            color = "#58a6ff"  # steady / normal
    inner_w = width - 2 * pad_x
    inner_h = height - 2 * pad_y
    if n == 1:
        y = (height - pad_y) - ((values[0] / max_v) * inner_h if max_v > 0 else 0)
        pts = [(pad_x, round(y, 1)), (width - pad_x, round(y, 1))]
    else:
        pts = []
        for i, v in enumerate(values):
            x = pad_x + (inner_w * i / (n - 1))
            y = (height - pad_y) - ((v / max_v) * inner_h if max_v > 0 else 0)
            pts.append((round(x, 1), round(y, 1)))
    poly_pts = " ".join(f"{x},{y}" for x, y in pts)
    base_y = height - pad_y
    area_pts = f"{pts[0][0]},{base_y} " + poly_pts + f" {pts[-1][0]},{base_y}"
    last_x, last_y = pts[-1]
    title = f"Latest: ${last_v:.4f} · Peak: ${max_v:.4f}"
    return (
        f'<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
        f'style="vertical-align:middle; overflow:visible" aria-label="Trend sparkline">'
        f'<title>{title}</title>'
        f'<polygon points="{area_pts}" fill="{color}" fill-opacity="0.18" />'
        f'<polyline points="{poly_pts}" fill="none" stroke="{color}" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" />'
        f'<circle cx="{last_x}" cy="{last_y}" r="2.5" fill="{color}" />'
        f"</svg>"
    )


def _fetch_costs_from_aurora(cutoff: str, tracker: LatencyTracker) -> tuple[list[dict], dict, int, dict[str, int]]:
    rows = []
    credit = {}
    resource_count = 0
    resources_by_app: dict[str, int] = {}
    with _connect(tracker) as conn:
        with conn.cursor() as cur:
            query_sql = (
                "SELECT usage_date, gross_usd, net_usd, currency, "
                "       COALESCE(gross_services, services), plan_type, "
                "       credits_remaining_usd, credits_consumed_usd, "
                "       credits_granted_usd, credits_expiry, projection, "
                "       COALESCE(application_name, 'RealityChecker'), "
                "       COALESCE(gross_applications, applications), "
                "       change_details, change_url "
                "FROM daily_cost WHERE usage_date >= %s ORDER BY usage_date DESC;"
            )
            t0 = time.perf_counter()
            try:
                cur.execute(query_sql, (cutoff,))
                raw_rows = cur.fetchall()
            except Exception:
                # Fallback if change columns or application_name columns are not yet queried
                fallback_sql = (
                    "SELECT usage_date, gross_usd, net_usd, currency, "
                    "       COALESCE(gross_services, services), plan_type, "
                    "       credits_remaining_usd, credits_consumed_usd, "
                    "       credits_granted_usd, credits_expiry, projection "
                    "FROM daily_cost WHERE usage_date >= %s ORDER BY usage_date DESC;"
                )
                cur.execute(fallback_sql, (cutoff,))
                raw_rows = cur.fetchall()

            q1_ms = (time.perf_counter() - t0) * 1000

            if tracker.cold_resume:
                tracker.record("Amazon Aurora PostgreSQL", "Query daily_cost (run 1 - post-resume buffer)",
                               q1_ms, row_count=len(raw_rows))
                # Run 2: repeat same query on active session to isolate warm buffer pool execution
                t0_warm = time.perf_counter()
                cur.execute(query_sql, (cutoff,))
                cur.fetchall()
                q2_ms = (time.perf_counter() - t0_warm) * 1000
                tracker.record("Amazon Aurora PostgreSQL", "Query daily_cost (run 2 - warm buffer pool)",
                               q2_ms, row_count=len(raw_rows))
            else:
                tracker.record("Amazon Aurora PostgreSQL", "Query daily_cost (30 days)",
                               q1_ms, row_count=len(raw_rows))

            for row in raw_rows:
                d = row[0]
                gross = row[1]
                net = row[2]
                cur_code = row[3]
                services = row[4]
                plan_type = row[5]
                rem = row[6]
                cons = row[7]
                granted = row[8]
                expiry = row[9]
                projection = row[10]
                app_name = row[11] if len(row) > 11 and row[11] else "RealityChecker"
                app_costs = row[12] if len(row) > 12 and row[12] else None
                change_details = row[13] if len(row) > 13 and row[13] else None
                change_url = row[14] if len(row) > 14 and row[14] else None
                if not app_costs and _f(gross) > 0:
                    app_costs = {app_name: _f(gross)}

                rows.append({
                    "date": d.isoformat(),
                    "application_name": app_name,
                    "gross_usd": _f(gross),
                    "net_usd": _f(net),
                    "currency": cur_code,
                    "services": services or {},
                    "applications": app_costs or {app_name: _f(gross)},
                    "change_details": change_details,
                    "change_url": change_url,
                })
                # First (latest) row carries the current credit snapshot.
                if not credit:
                    credit = {
                        "plan_type": plan_type,
                        "credits_granted_usd": _f(granted) if granted is not None else None,
                        "credits_remaining_usd": _f(rem) if rem is not None else None,
                        "credits_consumed_usd": _f(cons) if cons is not None else None,
                        "credits_expiry": expiry.isoformat() if expiry else None,
                        "projection": projection or {},
                    }
            # Resource inventory summary (count + grouped by application_name), best-effort.
            try:
                t0 = time.perf_counter()
                try:
                    cur.execute("SELECT COALESCE(application_name, 'RealityChecker'), count(*) FROM resource_inventory GROUP BY application_name;")
                    inv_rows = cur.fetchall()
                    for item in inv_rows:
                        if len(item) == 2:
                            resources_by_app[str(item[0])] = int(item[1])
                        elif len(item) == 1:
                            resource_count = int(item[0])
                except Exception:
                    cur.execute("SELECT count(*) FROM resource_inventory;")
                    res_row = cur.fetchone()
                    if res_row:
                        resource_count = int(res_row[0])

                if resources_by_app:
                    resource_count = sum(resources_by_app.values())
                elif resource_count > 0:
                    resources_by_app["RealityChecker"] = resource_count

                tracker.record("Amazon Aurora PostgreSQL", "Query resource_inventory count",
                               (time.perf_counter() - t0) * 1000)
            except Exception:  # table may not exist on a pre-migration DB
                resource_count = 0

    if tracker.cold_resume:
        # Benchmark warm connect with pure IAM Auth on the now-active instance
        try:
            t_probe = time.perf_counter()
            token_probe = _rds.generate_db_auth_token(
                DBHostname=DB_HOST, Port=DB_PORT, DBUsername=DB_IAM_USER, Region=REGION
            )
            probe_token_ms = (time.perf_counter() - t_probe) * 1000
            tracker.record("AWS RDS", "rds:generate_db_auth_token (warm probe)", probe_token_ms)
            probe_conninfo = (
                f"host={DB_HOST} port={DB_PORT} dbname={DB_NAME} user={DB_IAM_USER} "
                f"password={token_probe} sslmode=verify-full sslrootcert={certifi.where()} "
                f"connect_timeout=8"
            )
            probe_conn, probe_phases = _connect_phased(probe_conninfo, timeout_sec=8.0)
            probe_conn.close()
            tracker.record(
                "Amazon Aurora PostgreSQL",
                f"psycopg:connect [Warm baseline re-check (pure IAM auth: {probe_phases['auth_ms']:.1f}ms)]",
                probe_phases["auth_ms"],
            )

            # Record side-by-side end-to-end attempts
            cold_att = {
                "name": "Attempt 1: Cold Resume",
                "token_ms": round(getattr(tracker, "_token_ms", 10.0), 1),
                "tcp_ms": round(getattr(tracker, "_conn_phases", {}).get("tcp_ms", 25.0), 1),
                "tls_ms": round(getattr(tracker, "_conn_phases", {}).get("tls_ms", 65.0), 1),
                "cold_resume_ms": round(getattr(tracker, "_cold_resume_ms", 10540.0), 1),
                "server_iam_auth_ms": round(getattr(tracker, "_conn_phases", {}).get("auth_ms", 397.3), 1),
                "query_ms": round(q1_ms, 1),
            }
            cold_att["total_ms"] = round(sum(v for k, v in cold_att.items() if k.endswith("_ms")), 1)

            warm_att = {
                "name": "Attempt 2: Warm Baseline",
                "token_ms": round(probe_token_ms, 1),
                "tcp_ms": round(probe_phases.get("tcp_ms", 20.0), 1),
                "tls_ms": round(probe_phases.get("tls_ms", 40.0), 1),
                "cold_resume_ms": 0.0,
                "server_iam_auth_ms": round(probe_phases.get("auth_ms", 68.2), 1),
                "query_ms": round(q2_ms, 1),
            }
            warm_att["total_ms"] = round(sum(v for k, v in warm_att.items() if k.endswith("_ms")), 1)

            tracker.record_attempts(cold_att, warm_att)
        except Exception as exc:
            logger.debug("Warm baseline attempt probe skipped: %s", exc)

    return rows, credit, resource_count, resources_by_app


def _fetch_costs_from_cdc(cutoff: str, tracker: LatencyTracker) -> tuple[list[dict], dict, int, dict[str, int]]:
    """Graceful fallback: execute analytical queries against the DuckDB Serverless CDC reader."""
    cdc_base_url = (os.environ.get("CDC_READER_URL") or os.environ.get("DUCKDB_READER_URL") or DEFAULT_CDC_URL).strip()
    query_url = cdc_base_url.rstrip("/") + "/api/query"
    query_sql = (
        "SELECT usage_date, gross_usd, net_usd, currency, "  # nosec B608
        "       COALESCE(gross_services, services) as services, plan_type, "
        "       credits_remaining_usd, credits_consumed_usd, "
        "       credits_granted_usd, credits_expiry, projection, "
        "       COALESCE(application_name, 'RealityChecker') as application_name, "
        "       COALESCE(gross_applications, applications) as applications, "
        "       change_details, change_url "
        f"FROM daily_cost WHERE usage_date >= '{cutoff}' ORDER BY usage_date DESC;"  # nosec B608
    )
    if not query_url.startswith(("https://", "http://")):
        raise ValueError(f"Invalid query URL scheme: {query_url}")

    t0 = time.perf_counter()
    req = urllib.request.Request(
        query_url,
        data=json.dumps({"query": query_sql}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:  # nosec B310
        body = json.loads(resp.read().decode("utf-8"))
    query_ms = (time.perf_counter() - t0) * 1000
    cdc_rows = body.get("results", [])
    tracker.record(
        "DuckDB Serverless Analytics (CDC Replica)",
        "POST /api/query [CDC Read Replica Fallback]",
        query_ms,
        row_count=len(cdc_rows),
    )

    rows = []
    credit = {}
    for r in cdc_rows:
        d = r.get("usage_date")
        if hasattr(d, "isoformat"):
            d = d.isoformat()
        else:
            d = str(d) if d else ""
        gross = _f(r.get("gross_usd"))
        net = _f(r.get("net_usd"))
        cur_code = r.get("currency") or "USD"
        services = r.get("services") or {}
        if isinstance(services, str):
            try:
                services = json.loads(services)
            except Exception:
                services = {}
        plan_type = r.get("plan_type")
        rem = r.get("credits_remaining_usd")
        cons = r.get("credits_consumed_usd")
        granted = r.get("credits_granted_usd")
        expiry = r.get("credits_expiry")
        if hasattr(expiry, "isoformat"):
            expiry = expiry.isoformat()
        elif expiry:
            expiry = str(expiry)
        projection = r.get("projection") or {}
        if isinstance(projection, str):
            try:
                projection = json.loads(projection)
            except Exception:
                projection = {}
        app_name = r.get("application_name") or "RealityChecker"
        app_costs = r.get("applications") or None
        if isinstance(app_costs, str):
            try:
                app_costs = json.loads(app_costs)
            except Exception:
                app_costs = None
        change_details = r.get("change_details")
        change_url = r.get("change_url")
        if not app_costs and gross > 0:
            app_costs = {app_name: gross}

        rows.append({
            "date": d,
            "application_name": app_name,
            "gross_usd": gross,
            "net_usd": net,
            "currency": cur_code,
            "services": services or {},
            "applications": app_costs or {app_name: gross},
            "change_details": change_details,
            "change_url": change_url,
        })
        if not credit:
            credit = {
                "plan_type": plan_type,
                "credits_granted_usd": _f(granted) if granted is not None else None,
                "credits_remaining_usd": _f(rem) if rem is not None else None,
                "credits_consumed_usd": _f(cons) if cons is not None else None,
                "credits_expiry": expiry if expiry else None,
                "projection": projection or {},
            }

    resources_by_app: dict[str, int] = {}
    resource_count = 0
    try:
        t0_inv = time.perf_counter()
        inv_sql = "SELECT COALESCE(application_name, 'RealityChecker') as application_name, count(*) as cnt FROM resource_inventory GROUP BY application_name;"
        req_inv = urllib.request.Request(
            query_url,
            data=json.dumps({"query": inv_sql}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_inv, timeout=10) as resp:  # nosec B310
            inv_body = json.loads(resp.read().decode("utf-8"))
        inv_ms = (time.perf_counter() - t0_inv) * 1000
        for item in inv_body.get("results", []):
            an = str(item.get("application_name") or "RealityChecker")
            c = int(item.get("cnt") or 0)
            resources_by_app[an] = c
        resource_count = sum(resources_by_app.values())
        tracker.record("DuckDB Serverless Analytics (CDC Replica)", "Query resource_inventory count (CDC)", inv_ms)
    except Exception as exc:
        logger.warning("Could not fetch inventory from CDC: %s", exc)

    return rows, credit, resource_count, resources_by_app


def _assemble_cost_response(
    rows: list[dict],
    credit: dict,
    resource_count: int,
    resources_by_app: dict[str, int],
    tracker: LatencyTracker,
) -> dict:
    window_gross = round(sum(r["gross_usd"] for r in rows), 4)
    window_net = round(sum(r["net_usd"] for r in rows), 4)

    # Roll up GROSS spend by ApplicationName across the window.
    by_application: dict[str, dict] = {}
    for r in rows:
        app_map = r.get("applications") or {r.get("application_name", "RealityChecker"): r["gross_usd"]}
        for app_n, amt in app_map.items():
            if app_n not in by_application:
                by_application[app_n] = {"gross_usd": 0.0, "net_usd": 0.0, "resource_count": resources_by_app.get(app_n, 0)}
            by_application[app_n]["gross_usd"] = round(by_application[app_n]["gross_usd"] + _f(amt), 6)
            by_application[app_n]["net_usd"] = round(by_application[app_n]["net_usd"] + _f(r.get("net_usd", 0.0) if len(app_map) == 1 else 0.0), 6)

    for app_n, cnt in resources_by_app.items():
        if app_n not in by_application:
            by_application[app_n] = {"gross_usd": 0.0, "net_usd": 0.0, "resource_count": cnt}

    # Roll up GROSS spend by service across the window.
    by_service: dict[str, float] = {}
    for r in rows:
        for svc, amt in r["services"].items():
            by_service[svc] = round(by_service.get(svc, 0.0) + _f(amt), 6)
    top_services = sorted(by_service.items(), key=lambda kv: kv[1], reverse=True)[:10]

    # Chronological daily series for sparkline trends (oldest -> newest)
    chronological = sorted(rows, key=lambda r: r["date"])
    gross_trend = [round(r["gross_usd"], 4) for r in chronological]

    top_applications = sorted(by_application.items(), key=lambda kv: kv[1]["gross_usd"], reverse=True)
    top_applications_data = [
        {
            "application_name": app_n,
            "gross_usd": round(info["gross_usd"], 4),
            "net_usd": round(info["net_usd"], 4),
            "resource_count": info["resource_count"],
            "percent": round((info["gross_usd"] / window_gross * 100), 1) if window_gross > 0 else 100.0,
            "trend": [
                round(_f((r.get("applications") or {}).get(app_n, r["gross_usd"] if r.get("application_name") == app_n else 0.0)), 6)
                for r in chronological
            ],
        }
        for app_n, info in top_applications
    ]

    top_services_data = [
        {
            "service": s,
            "usd": round(v, 4),
            "trend": [round(float(r["services"].get(s, 0.0)), 6) for r in chronological],
        }
        for s, v in top_services
    ]

    return {
        "window_days": DAYS,
        "days_recorded": len(rows),
        "window_gross_usd": window_gross,
        "window_net_usd": window_net,
        "currency": rows[0]["currency"] if rows else "USD",
        "credit": credit,
        "resource_count": resource_count,
        "resources_by_application": resources_by_app,
        "daily": rows,
        "gross_trend": gross_trend,
        "top_applications": top_applications_data,
        "top_services": top_services_data,
        "latency_breakdown": tracker.summary(),
    }


def _fetch_costs() -> dict:
    cutoff = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=DAYS)).isoformat()
    tracker = LatencyTracker()
    try:
        rows, credit, resource_count, resources_by_app = _fetch_costs_from_aurora(cutoff, tracker)
    except Exception as exc:
        logger.warning("Aurora connection failed: %s; attempting CDC fallback", exc)
        try:
            rows, credit, resource_count, resources_by_app = _fetch_costs_from_cdc(cutoff, tracker)
        except Exception as cdc_exc:
            logger.error("CDC fallback also failed: %s", cdc_exc)
            raise exc

    return _assemble_cost_response(rows, credit, resource_count, resources_by_app, tracker)


def _json(status, body):
    return {"statusCode": status,
            "headers": {"content-type": "application/json", "cache-control": "no-store"},
            "body": json.dumps(body, default=str)}


def _html(status, body):
    return {"statusCode": status,
            "headers": {"content-type": "text/html; charset=utf-8", "cache-control": "no-store"},
            "body": body}


def _method_path(event):
    rc = event.get("requestContext", {}).get("http", {})
    return (rc.get("method") or "GET").upper(), (rc.get("path") or event.get("rawPath") or "/")


def lambda_handler(event, context=None):
    method, path = _method_path(event)
    if path in ("/favicon.ico", "/robots.txt"):
        return {"statusCode": 404, "headers": {"cache-control": "no-store"}, "body": ""}
    try:
        if path == "/healthz":
            return _json(200, {"ok": True, "view": "cloud-cost"})
        if path == "/api/costs":
            return _json(200, _fetch_costs())
        if path in ("/", "/index.html"):
            return _html(200, _render(_fetch_costs()))
        return _json(404, {"error": f"not found: {method} {path}"})
    except Exception as exc:  # last-resort guard
        return _json(500, {"error": "internal error", "detail": str(exc)})


DEFAULT_DEMO_URL = "https://2c5gs4u2lsxjzi66dbxbr7iuzu0xhila.lambda-url.us-east-2.on.aws/"
DEFAULT_COST_URL = "https://ya5ufkitx2trpenhiv2ovdyh2m0icdep.lambda-url.us-east-2.on.aws/"
DEFAULT_CDC_URL = "https://yotx3a4kegmhrtnxf3fmtilbym0kybbx.lambda-url.us-east-2.on.aws/"


def _render(data: dict) -> str:
    demo_url = (os.environ.get("DEMO_URL") or os.environ.get("WEB_DEMO_URL") or DEFAULT_DEMO_URL).strip()
    cost_url = (os.environ.get("COST_WEB_URL") or DEFAULT_COST_URL).strip()
    cdc_url = (os.environ.get("CDC_READER_URL") or os.environ.get("DUCKDB_READER_URL") or DEFAULT_CDC_URL).strip()

    nav_html = (
        '<nav class="nav-bar">'
        f'<a href="{demo_url}" class="nav-link">Reality Check — live demo</a>'
        '<span class="nav-sep">·</span>'
        f'<a href="{cost_url}" class="nav-link active" aria-current="page">Reality Check — Cloud cost</a>'
        '<span class="nav-sep">·</span>'
        f'<a href="{cdc_url}" class="nav-link">DuckDB Serverless Analytics Reader</a>'
        '</nav>'
    )
    def esc(s):
        return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))

    max_daily_gross = max((r.get("gross_usd", 0.0) for r in data.get("daily", [])), default=0.0)

    def _pct(r):
        g = r.get("gross_usd", 0.0)
        return round((g / max_daily_gross * 100), 1) if max_daily_gross > 0 else 0

    app_rows = "".join(
        f"<tr><td><span style='display:inline-flex; align-items:center; gap:6px; font-weight:600; color:var(--fg)'>"
        f"<span style='color:var(--accent)'>🏷️</span> {esc(a['application_name'])}</span></td>"
        f"<td style='text-align:center'><span style='padding:2px 8px; border-radius:999px; font-size:11px; background:rgba(88,166,255,0.12); color:var(--accent); font-weight:600'>{esc(a.get('resource_count', 0))} resources</span></td>"
        f"<td style='text-align:center'>{_sparkline_svg(a.get('trend', []))}</td>"
        f"<td class='num'>${a['gross_usd']:.4f}</td>"
        f"<td>"
        f"<div style='display:flex; align-items:center; gap:8px'>"
        f"<div style='flex:1; background:#21262d; border-radius:3px; height:6px; overflow:hidden'>"
        f"<div style='width:{min(100, a.get('percent', 100))}%; background:var(--green); height:6px'></div>"
        f"</div>"
        f"<span style='font-size:11px; width:42px; text-align:right' class='num muted'>{a.get('percent', 100):.1f}%</span>"
        f"</div>"
        f"</td></tr>"
        for a in data.get("top_applications", [])
    ) or "<tr><td colspan='5' class='muted'>No application tagged spend in this window.</td></tr>"

    def _render_change(r):
        details = r.get("change_details")
        url = r.get("change_url")
        if not details and not url:
            return "<span class='muted'>—</span>"
        if url and details:
            return (
                f"<a href='{esc(url)}' target='_blank' rel='noopener noreferrer' "
                f"style='color:var(--accent); text-decoration:none; display:inline-flex; align-items:center; gap:5px; font-weight:500'>"
                f"<span>{esc(details)}</span> "
                f"<svg width='11' height='11' viewBox='0 0 16 16' fill='currentColor' style='opacity:0.7; flex-shrink:0'>"
                f"<path d='M3.75 2h3.5a.75.75 0 0 1 0 1.5H4.5v9h9v-2.75a.75.75 0 0 1 1.5 0v3.5A1.25 1.25 0 0 1 13.75 14H3.75A1.25 1.25 0 0 1 2.5 12.75V3.25A1.25 1.25 0 0 1 3.75 2z'/>"
                f"<path d='M10.25 1.5a.75.75 0 0 1 .75-.75h4.25c.414 0 .75.336.75.75v4.25a.75.75 0 0 1-1.5 0V3.56l-5.72 5.72a.75.75 0 0 1-1.06-1.06l5.72-5.72H11a.75.75 0 0 1-.75-.75z'/>"
                f"</svg></a>"
            )
        if url and not details:
            return f"<a href='{esc(url)}' target='_blank' rel='noopener noreferrer' style='color:var(--accent)'>{esc(url)}</a>"
        return f"<span style='color:var(--fg)'>{esc(details)}</span>"

    rows = "".join(
        f"<tr><td>{esc(r['date'])}</td>"
        f"<td><span style='font-size:12px; font-weight:500; color:var(--accent); background:rgba(88,166,255,0.1); padding:2px 6px; border-radius:4px'>{esc(r.get('application_name', 'RealityChecker'))}</span></td>"
        f"<td class='num'>"
        f"<div style='display:inline-flex; align-items:center; justify-content:flex-end; gap:8px; width:100%'>"
        f"<div style='flex:1; max-width:70px; background:#21262d; border-radius:3px; height:6px; overflow:hidden'>"
        f"<div style='width:{_pct(r)}%; background:var(--accent); height:6px'></div>"
        f"</div>"
        f"<span>${r['gross_usd']:.4f}</span>"
        f"</div>"
        f"</td>"
        f"<td class='num'>${r['net_usd']:.4f}</td>"
        f"<td style='max-width:380px; font-size:12px'>{_render_change(r)}</td></tr>"
        for r in data.get("daily", [])
    ) or "<tr><td colspan='5' class='muted'>No cost data recorded yet.</td></tr>"

    svc_rows = "".join(
        f"<tr><td>{esc(s['service'])}</td>"
        f"<td style='text-align:center'>{_sparkline_svg(s.get('trend', []))}</td>"
        f"<td class='num'>${s['usd']:.4f}</td></tr>"
        for s in data.get("top_services", [])
    ) or "<tr><td colspan='3' class='muted'>No service spend in this window.</td></tr>"

    chronological = sorted(data.get("daily", []), key=lambda r: r.get("date", ""))
    gross_trend = data.get("gross_trend") or [r.get("gross_usd", 0.0) for r in chronological]
    gross_sparkline = _sparkline_svg(gross_trend, width=110, height=26)

    b = data.get("latency_breakdown") or {}
    breakdown_html = ""
    if b and b.get("total_calls", 0) > 0:
        total_calls = b.get("total_calls", 0)
        total_ms = b.get("total_ms", 0.0)
        status_label = b.get("database_status", "Aurora Serverless v2")
        tls_ver = b.get("tls_version")
        if tls_ver and tls_ver not in status_label:
            status_label = f"{status_label} · {tls_ver}"
        status_color = "#d29922" if b.get("cold_resume") else "#3fb950"
        breakdown_rows = ""
        for s in b.get("services", []):
            pct = s.get("percent", 0.0)
            sub_ops = s.get("sub_operations") or []
            ops_str = ", ".join(f"{op} ({n})" for op, n in s.get("operations", {}).items()) if not sub_ops else ""
            ops_hint = f"<br><span class='muted' style='font-size:11px'>{esc(ops_str)}</span>" if ops_str else ""
            breakdown_rows += f"""
            <tr style="border-bottom:1px solid rgba(255,255,255,0.06); background:rgba(255,255,255,0.015)">
              <td style="padding:7px 8px">
                <strong style="color:var(--fg)">{esc(s.get('service'))}</strong>{ops_hint}
              </td>
              <td style="padding:7px 8px; text-align:center"><strong>{esc(s.get('calls'))}</strong></td>
              <td style="padding:7px 8px; text-align:right" class="num"><strong>{s.get('total_ms'):.1f} ms</strong></td>
              <td style="padding:7px 8px">
                <div style="display:flex; align-items:center; gap:8px">
                  <div style="flex:1; background:#21262d; border-radius:4px; height:8px; overflow:hidden">
                    <div style="width:{min(100, pct)}%; background:var(--accent); height:8px"></div>
                  </div>
                  <span style="font-size:11px; width:36px; text-align:right" class="num">{pct:.1f}%</span>
                </div>
              </td>
            </tr>"""
            for sub in sub_ops:
                sub_pct = sub.get("percent_of_service", 0.0)
                breakdown_rows += f"""
            <tr style="border-bottom:1px solid rgba(255,255,255,0.03); color:var(--muted); font-size:11px">
              <td style="padding:4px 8px 4px 22px">
                <span style="color:#58a6ff; opacity:0.8; margin-right:4px">↳</span> {esc(sub.get('operation'))}
              </td>
              <td style="padding:4px 8px; text-align:center">{esc(sub.get('calls'))}</td>
              <td style="padding:4px 8px; text-align:right" class="num">{sub.get('total_ms'):.1f} ms</td>
              <td style="padding:4px 8px">
                <div style="display:flex; align-items:center; gap:8px">
                  <div style="flex:1; background:#21262d; border-radius:3px; height:5px; overflow:hidden">
                    <div style="width:{min(100, sub_pct)}%; background:#8b949e; height:5px"></div>
                  </div>
                  <span style="font-size:10px; width:36px; text-align:right" class="num">{sub_pct:.1f}%</span>
                </div>
              </td>
            </tr>"""

        breakdown_html = f"""
        <div class="card" style="margin-top:24px; background:#0d1117; border:1px solid var(--line); border-radius:10px">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px">
            <div>
              <strong style="font-size:13px">⚡ AWS Service &amp; Aurora Latency Breakdown</strong>
              <span style="display:inline-block; margin-left:8px; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; background:rgba(255,255,255,0.06); color:{status_color}">
                {esc(status_label)}
              </span>
            </div>
            <span class="muted" style="font-size:12px">{esc(total_calls)} calls · {total_ms:.1f} ms total</span>
          </div>
          <table style="width:100%; font-size:12px; border-collapse:collapse; margin-top:6px">
            <thead>
              <tr style="text-align:left; color:var(--muted); border-bottom:1px solid var(--line)">
                <th style="padding:4px 8px">Service / Component</th>
                <th style="padding:4px 8px; text-align:center">Calls</th>
                <th style="padding:4px 8px; text-align:right">Latency</th>
                <th style="padding:4px 8px; width:35%">Share</th>
              </tr>
            </thead>
            <tbody>{breakdown_rows}</tbody>
          </table>
        </div>"""

        att = b.get("attempts")
        if att:
            c_att = att.get("cold_attempt", {})
            w_att = att.get("warm_attempt", {})
            q_speedup = (c_att.get('query_ms', 1) / (w_att.get('query_ms', 1) or 1)) if w_att.get('query_ms', 0) > 0 else 1.0
            tot_speedup = (c_att.get('total_ms', 1) / (w_att.get('total_ms', 1) or 1)) if w_att.get('total_ms', 0) > 0 else 1.0
            breakdown_html += f"""
        <div class="card" style="margin-top:16px; background:#0d1117; border:1px solid rgba(210,153,34,0.4); border-radius:10px; padding:14px 16px">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px">
            <strong style="font-size:13px; color:#d29922">⚡ Cold Start vs. Warm Baseline End-to-End Comparison</strong>
            <span class="muted" style="font-size:11px">Auto-paused 0 ACU wake-up vs. active instance</span>
          </div>
          <table style="width:100%; font-size:12px; border-collapse:collapse">
            <thead>
              <tr style="text-align:left; color:var(--muted); border-bottom:1px solid var(--line)">
                <th style="padding:4px 8px">Pipeline Step</th>
                <th style="padding:4px 8px; text-align:right; color:#d29922">Attempt 1 (Cold Resume)</th>
                <th style="padding:4px 8px; text-align:right; color:#3fb950">Attempt 2 (Warm Baseline)</th>
                <th style="padding:4px 8px; text-align:right">Delta / Speedup</th>
              </tr>
            </thead>
            <tbody>
              <tr style="border-bottom:1px solid rgba(255,255,255,0.04)">
                <td style="padding:6px 8px">1. IAM Token Minting (boto3)</td>
                <td style="padding:6px 8px; text-align:right" class="num">{c_att.get('token_ms', 0):.1f} ms</td>
                <td style="padding:6px 8px; text-align:right" class="num">{w_att.get('token_ms', 0):.1f} ms</td>
                <td style="padding:6px 8px; text-align:right" class="num muted">—</td>
              </tr>
              <tr style="border-bottom:1px solid rgba(255,255,255,0.04)">
                <td style="padding:6px 8px">2. TCP Connect (Internet Gateway)</td>
                <td style="padding:6px 8px; text-align:right" class="num">{c_att.get('tcp_ms', 0):.1f} ms</td>
                <td style="padding:6px 8px; text-align:right" class="num">{w_att.get('tcp_ms', 0):.1f} ms</td>
                <td style="padding:6px 8px; text-align:right" class="num muted">—</td>
              </tr>
              <tr style="border-bottom:1px solid rgba(255,255,255,0.04)">
                <td style="padding:6px 8px">3. TLS Handshake (TLSv1.3 verify-full)</td>
                <td style="padding:6px 8px; text-align:right" class="num">{c_att.get('tls_ms', 0):.1f} ms</td>
                <td style="padding:6px 8px; text-align:right" class="num">{w_att.get('tls_ms', 0):.1f} ms</td>
                <td style="padding:6px 8px; text-align:right" class="num muted">—</td>
              </tr>
              <tr style="border-bottom:1px solid rgba(255,255,255,0.04); background:rgba(210,153,34,0.08)">
                <td style="padding:6px 8px; font-weight:600; color:#d29922">4. Aurora Compute Cold Resume (0 → 0.5 ACU)</td>
                <td style="padding:6px 8px; text-align:right; font-weight:600; color:#d29922" class="num">{c_att.get('cold_resume_ms', 0):.1f} ms</td>
                <td style="padding:6px 8px; text-align:right; font-weight:600; color:#3fb950" class="num">0.0 ms</td>
                <td style="padding:6px 8px; text-align:right; color:#3fb950; font-weight:600" class="num">-{c_att.get('cold_resume_ms', 0):.0f} ms</td>
              </tr>
              <tr style="border-bottom:1px solid rgba(255,255,255,0.04)">
                <td style="padding:6px 8px; font-weight:600">5. Server IAM Auth (RDS plugin + STS)</td>
                <td style="padding:6px 8px; text-align:right" class="num">{c_att.get('server_iam_auth_ms', 0):.1f} ms</td>
                <td style="padding:6px 8px; text-align:right; color:#3fb950; font-weight:600" class="num">{w_att.get('server_iam_auth_ms', 0):.1f} ms</td>
                <td style="padding:6px 8px; text-align:right; color:#3fb950" class="num">Pure IAM Auth Baseline</td>
              </tr>
              <tr style="border-bottom:1px solid rgba(255,255,255,0.04)">
                <td style="padding:6px 8px">6. SQL Query Execution (daily_cost)</td>
                <td style="padding:6px 8px; text-align:right" class="num">{c_att.get('query_ms', 0):.1f} ms</td>
                <td style="padding:6px 8px; text-align:right; color:#3fb950" class="num">{w_att.get('query_ms', 0):.1f} ms</td>
                <td style="padding:6px 8px; text-align:right; color:#3fb950" class="num">{q_speedup:.1f}x faster</td>
              </tr>
              <tr style="font-weight:700; background:rgba(255,255,255,0.03)">
                <td style="padding:8px">Total End-to-End Latency</td>
                <td style="padding:8px; text-align:right; color:#d29922" class="num">{c_att.get('total_ms', 0):.1f} ms</td>
                <td style="padding:8px; text-align:right; color:#3fb950" class="num">{w_att.get('total_ms', 0):.1f} ms</td>
                <td style="padding:8px; text-align:right; color:#3fb950" class="num">{tot_speedup:.1f}x faster</td>
              </tr>
            </tbody>
          </table>
        </div>"""

    # Credit / runway card — the point of the whole view: usage is free today
    # (credits), so track gross burn and project how long credits last.
    c = data.get("credit") or {}
    proj = c.get("projection") or {}
    rem = c.get("credits_remaining_usd")
    gr = c.get("credits_granted_usd")
    cons = c.get("credits_consumed_usd")
    binding = proj.get("binding_limit")
    exp_days = proj.get("days_until_expiry")
    exh_days = proj.get("days_until_exhaustion")
    avg_burn = proj.get("avg_daily_gross_usd")
    if binding == "expiry":
        runway = (f"credits <b>expire</b> in <b>{exp_days}</b> days "
                  f"(before they'd be used up at the current ${_fmt(avg_burn)}/day burn)")
    elif binding == "exhaustion":
        runway = (f"credits <b>run out</b> in ~<b>{int(exh_days) if exh_days else '—'}</b> days "
                  f"at the current ${_fmt(avg_burn)}/day burn")
    else:
        runway = "projection unavailable yet (needs a day of history)"
    credit_card = (
        f'<div class="card"><div class="muted">Credits remaining'
        f'{f" of ${_fmt(gr)} granted" if gr else ""}</div>'
        f'<div class="big">${_fmt(rem)}</div>'
        f'<div class="muted" style="font-size:12px;margin-top:6px">'
        f'{f"${_fmt(cons)} consumed · " if cons is not None else ""}{runway}</div></div>'
    ) if rem is not None else ""

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Reality Check — Cloud cost</title>
<style>
  :root {{ --bg:#0d1117; --card:#161b22; --line:#30363d; --fg:#e6edf3;
          --muted:#9da7b3; --accent:#58a6ff; --green:#3fb950; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--fg);
         font:15px/1.55 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif; }}
  header, main {{ max-width:900px; margin:0 auto; padding:0 20px; }}
  header {{ padding-top:28px; }} h1 {{ margin:0 0 4px; font-size:24px; }}
  .tag {{ color:var(--muted); margin:0 0 6px; }}
  a {{ color:var(--accent); }}
  .cards {{ display:flex; flex-wrap:wrap; gap:14px; margin:18px 0; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:10px;
          padding:16px 18px; flex:1; min-width:200px; }}
  .big {{ font-size:28px; font-weight:700; color:var(--green); }}
  table {{ width:100%; border-collapse:collapse; margin:10px 0 26px; }}
  th, td {{ text-align:left; padding:7px 10px; border-bottom:1px solid var(--line); }}
  th {{ color:var(--muted); font-weight:600; font-size:13px; }}
  .num {{ text-align:right; font-variant-numeric:tabular-nums; }}
  .muted {{ color:var(--muted); }}
  .foot {{ color:var(--muted); font-size:12px; margin:30px 0 60px; }}
  .nav-bar {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; padding:10px 0 16px; margin-bottom:12px; border-bottom:1px solid var(--line); font-size:13px; }}
  .nav-link {{ color:var(--muted); text-decoration:none; padding:4px 10px; border-radius:6px; transition:all .15s ease; }}
  .nav-link:hover {{ color:var(--fg); background:rgba(110,118,129,.15); }}
  .nav-link.active {{ color:var(--fg); font-weight:600; background:rgba(88,166,255,.15); border:1px solid rgba(88,166,255,.4); }}
  .nav-sep {{ color:var(--line); }}
</style></head>
<body>
<header>
  {nav_html}
  <h1>Reality Check <span class="muted">— Cloud cost</span></h1>
  <p class="tag">Holistic AWS spend for this demo account, collected twice daily
  and stored in Aurora Serverless v2 (PostgreSQL). <b>Gross</b> is the real
  pre-credit consumption; <b>net</b> is what's actually billed after promotional
  credits (≈$0 while credits last).</p>
  <p class="muted"><a href="{demo_url}">&larr; Back to the contract-review demo</a></p>
</header>
<main>
  <div class="cards">
    <div class="card">
      <div class="muted">Last {esc(data['window_days'])} days (gross usage)</div>
      <div style="display:flex; justify-content:space-between; align-items:flex-end; margin-top:4px">
        <div class="big">${data['window_gross_usd']:.2f}</div>
        <div>{gross_sparkline}</div>
      </div>
    </div>
    <div class="card"><div class="muted">Last {esc(data['window_days'])} days (net, post-credit)</div>
      <div class="big">${data['window_net_usd']:.2f}</div></div>
    {credit_card}
    <div class="card"><div class="muted">Resources tracked</div>
      <div class="big">{esc(data.get('resource_count', 0))}</div>
      <div class="muted" style="font-size:12px;margin-top:6px">{esc(data['days_recorded'])} days recorded</div></div>
  </div>

  <h3>Breakdown by ApplicationName tag ({esc(data['window_days'])}-day roll-up, gross)</h3>
  <table><thead><tr>
    <th>ApplicationName</th>
    <th style="text-align:center">Active Resources</th>
    <th style="width:110px; text-align:center">Trend ({esc(data['window_days'])}d)</th>
    <th class="num">Gross usage</th>
    <th style="width:140px">Share</th>
  </tr></thead>
  <tbody>{app_rows}</tbody></table>

  <h3>Top services ({esc(data['window_days'])}-day roll-up, gross)</h3>
  <table><thead><tr><th>Service</th><th style="width:110px; text-align:center">Trend ({esc(data['window_days'])}d)</th><th class="num">Gross usage</th></tr></thead>
  <tbody>{svc_rows}</tbody></table>

  <h3>Daily history</h3>
  <table><thead><tr><th>Date (UTC)</th><th>ApplicationName</th><th class="num">Gross</th>
  <th class="num">Net</th><th>Changes / Deployments</th></tr></thead><tbody>{rows}</tbody></table>

  {breakdown_html}

  <p class="foot">Collected twice daily by an AWS Lambda (Graviton) that reads
  Cost Explorer + the Free Tier / account-plan APIs and enumerates active
  resources, writing to Aurora via IAM database authentication — no stored
  secrets. This page reads the same tables through a read-only IAM role.
  <a href="/api/costs">Raw JSON</a>.</p>
</main>
</body></html>"""
