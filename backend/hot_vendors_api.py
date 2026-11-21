"""Hot Vendor uploads + scoring API.

  POST   /api/hot-vendors/score-csv         upload CSV → v4 pipeline → persist (UPSERT)
  PATCH  /api/hot-vendors/status            set user-flag for an address (green/yellow/red)
  GET    /api/hot-vendors/uploads/<id>/excel rebuild .xlsx report from DB
  POST   /api/hot-vendors/uploads           legacy: insert pre-scored rows
  GET    /api/hot-vendors/uploads           list all uploads
  GET    /api/hot-vendors/uploads/<id>      one upload + its properties
  DELETE /api/hot-vendors/uploads/<id>      cascade delete
  GET    /api/hot-vendors/lookup            normalized-address lookup for pipeline auto-match
"""

import json
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta
from flask import jsonify, request, send_file

# Hot Vendor uploads expire 60 days after upload — RP Data goes stale
# fast and re-importing forces the user to refresh their prospecting
# list with current ownership, holding-period, and gain data.
HV_EXPIRY_DAYS = 60
HV_EXPIRY_WARN_DAYS = 7


def _parse_uploaded_at(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).strip()
    if not s:
        return None
    # Accept the few formats sqlite / psycopg2 / Postgres TIMESTAMP can
    # round-trip: ISO with or without microseconds, with or without
    # timezone, and the SQLite "YYYY-MM-DD HH:MM:SS" form.
    for fmt in ('%Y-%m-%d %H:%M:%S.%f', '%Y-%m-%d %H:%M:%S',
                '%Y-%m-%dT%H:%M:%S.%f', '%Y-%m-%dT%H:%M:%S',
                '%Y-%m-%d'):
        try:
            return datetime.strptime(s[:26] if '.' in s else s[:19], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s.replace('Z', '+00:00').split('+')[0])
    except Exception:
        return None


def _expiry_fields(uploaded_at_value):
    """Return {expires_at, days_remaining, is_expired} for an upload row.
    Falls back to a permissive (never-expired) shape when we can't parse
    uploaded_at — better than locking the user out over a bad timestamp."""
    dt = _parse_uploaded_at(uploaded_at_value)
    if not dt:
        return {'expires_at': None, 'days_remaining': None, 'is_expired': False}
    expires = dt + timedelta(days=HV_EXPIRY_DAYS)
    remaining = (expires - datetime.utcnow()).days
    return {
        'expires_at': expires.isoformat(),
        'days_remaining': remaining,
        'is_expired': remaining < 0,
    }

from database import get_db, normalize_address, USE_POSTGRES
from admin_api import get_user_allowed_suburb_names, user_can_access_suburb, get_current_user

logger = logging.getLogger(__name__)


# In-memory job registry for async CSV scoring. Free-tier Render only
# gives gunicorn 120s of wall time per request; large suburbs (Ellenbrook,
# Mandurah) blow through that. The async route reads the file bytes,
# returns a job_id immediately, and a background thread does the heavy
# lifting. Worker restart drops in-flight jobs — fine for beta, the
# user retries.
_hv_jobs = {}
_hv_jobs_lock = threading.Lock()
_HV_JOB_TTL_SECONDS = 3600  # 1h

# Same pattern for Excel report generation — `build_workbook` on a 9k-
# property upload can take 1-3 min on free-tier Render and blow the
# gateway timeout. We build in a thread, return 202 + job_id, and let
# the frontend poll then download from the worker once it's ready.
_hv_excel_jobs = {}
_hv_excel_jobs_lock = threading.Lock()
_HV_EXCEL_TTL_SECONDS = 600  # 10 min — file bytes evicted after that


def _hv_excel_set(job_id, **fields):
    with _hv_excel_jobs_lock:
        cur = _hv_excel_jobs.get(job_id) or {}
        cur.update(fields)
        cur['updated_at'] = time.time()
        _hv_excel_jobs[job_id] = cur


def _hv_excel_get(job_id):
    with _hv_excel_jobs_lock:
        return dict(_hv_excel_jobs.get(job_id) or {})


def _hv_excel_purge_expired():
    cutoff = time.time() - _HV_EXCEL_TTL_SECONDS
    with _hv_excel_jobs_lock:
        for k in [k for k, v in _hv_excel_jobs.items() if v.get('updated_at', 0) < cutoff]:
            _hv_excel_jobs.pop(k, None)


def _hv_job_set(job_id, **fields):
    with _hv_jobs_lock:
        cur = _hv_jobs.get(job_id) or {}
        cur.update(fields)
        cur['updated_at'] = time.time()
        _hv_jobs[job_id] = cur


def _job_visible(job):
    """A job (CSV scoring / Excel build) belongs to the user who started it.
    Jobs without an owner (legacy / in-flight at deploy) stay visible."""
    owner = (job or {}).get('user_id')
    if owner is None:
        return True
    u = get_current_user()
    if not u:
        return False
    return u['id'] == owner or (u.get('role') or '').lower() == 'admin'


def _hv_job_get(job_id):
    with _hv_jobs_lock:
        return dict(_hv_jobs.get(job_id) or {})


def _hv_jobs_purge_expired():
    cutoff = time.time() - _HV_JOB_TTL_SECONDS
    with _hv_jobs_lock:
        for k in [k for k, v in _hv_jobs.items() if v.get('updated_at', 0) < cutoff]:
            _hv_jobs.pop(k, None)


# Columns in hot_vendor_properties that we actually score / persist.
# Order matters: this drives the INSERT VALUES tuple.
_PROP_COLUMNS = [
    'address', 'suburb', 'type', 'bedrooms', 'bathrooms',
    'last_sale_price', 'owner_purchase_price', 'owner_purchase_date',
    'holding_years', 'sales_count', 'owner_gain_dollars', 'owner_gain_pct',
    'cagr', 'hold_score', 'type_score', 'gain_score', 'cagr_score',
    'freq_score', 'prof_score', 'final_score', 'category',
    'estimated_value', 'potential_profit', 'potential_profit_pct', 'rank',
    'current_owner', 'agency', 'agent',
]

# Status values shown in the UI dropdown. 'contacted' backs the
# "Log a call" one-click action; 'no_answer' is its couldn't-reach twin.
_VALID_STATUSES = {'contacted', 'no_answer', 'listed', 'pending', 'declined', '', None}


def _safe_int(v):
    try:
        return int(v) if v not in (None, '', 'N/A') else None
    except (ValueError, TypeError):
        return None


def _safe_float(v):
    try:
        return float(v) if v not in (None, '', 'N/A') else None
    except (ValueError, TypeError):
        return None


def _clean_address(raw):
    """Strip CSV scrape artefacts. Currently handles the duplicate-
    number prefix ("18 18 Timmi Lane" → "18 Timmi Lane") that some
    RP Data exports produce when the source field is concatenated
    twice. Idempotent on clean addresses."""
    if not raw:
        return ''
    s = str(raw).strip()
    parts = s.split()
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit() and parts[0] == parts[1]:
        s = ' '.join([parts[0]] + parts[2:])
    return s


def _coerce_property_row(p):
    return {
        'address': _clean_address(p.get('address')),
        'suburb': p.get('suburb'),
        'type': p.get('type'),
        'bedrooms': _safe_int(p.get('bedrooms')),
        'bathrooms': _safe_int(p.get('bathrooms')),
        'last_sale_price': _safe_int(p.get('last_sale_price')),
        'owner_purchase_price': _safe_int(p.get('owner_purchase_price')),
        'owner_purchase_date': p.get('owner_purchase_date'),
        'holding_years': _safe_float(p.get('holding_years')),
        'sales_count': _safe_int(p.get('sales_count')),
        'owner_gain_dollars': _safe_int(p.get('owner_gain_dollars')),
        'owner_gain_pct': _safe_float(p.get('owner_gain_pct')),
        'cagr': _safe_float(p.get('cagr')),
        'hold_score': _safe_int(p.get('hold_score')),
        'type_score': _safe_int(p.get('type_score')),
        'gain_score': _safe_int(p.get('gain_score')),
        'cagr_score': _safe_int(p.get('cagr_score')),
        'freq_score': _safe_int(p.get('freq_score')),
        'prof_score': _safe_int(p.get('prof_score')),
        'final_score': _safe_float(p.get('final_score')),
        'category': p.get('category'),
        'estimated_value': _safe_int(p.get('estimated_value')),
        'potential_profit': _safe_int(p.get('potential_profit')),
        'potential_profit_pct': _safe_float(p.get('potential_profit_pct')),
        'rank': _safe_int(p.get('rank')),
        'current_owner': p.get('current_owner'),
        'agency': p.get('agency'),
        'agent': p.get('agent'),
    }


def _create_upload_row(conn, meta):
    if USE_POSTGRES:
        cur = conn.execute(
            "INSERT INTO hot_vendor_uploads (agency, uploaded_by, suburb, filename, "
            "row_count, median_holding_years, metadata) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (meta.get('agency'), meta.get('uploaded_by'), meta.get('suburb'),
             meta.get('filename'), meta.get('row_count', 0),
             _safe_float(meta.get('median_holding_years')),
             meta.get('metadata'))
        )
        return cur.fetchone()['id']
    cur = conn.execute(
        "INSERT INTO hot_vendor_uploads (agency, uploaded_by, suburb, filename, "
        "row_count, median_holding_years, metadata) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (meta.get('agency'), meta.get('uploaded_by'), meta.get('suburb'),
         meta.get('filename'), meta.get('row_count', 0),
         _safe_float(meta.get('median_holding_years')),
         meta.get('metadata'))
    )
    return cur.lastrowid


# Bulk UPSERT the scored properties.
#
# Two changes vs. the previous plain-INSERT version:
#   1. Speed — execute_values batches 500 rows per round-trip (vs.
#      3,012 individual INSERTs that took >2 min and tripped the
#      gunicorn 120s timeout).
#   2. Re-upload safety — ON CONFLICT (normalized_address) DO UPDATE
#      so re-uploading the same suburb 6/12 months later REFRESHES
#      the existing rows (sale_date, owner, agency, agent, scores)
#      rather than creating duplicates. The user-status table
#      (hot_vendor_property_status) is keyed on the same address and
#      is untouched by this UPSERT, so colour flags survive.
def _insert_property_rows(conn, upload_id, rows, default_suburb=None):
    if not rows:
        return

    cols = ['upload_id', 'address', 'normalized_address'] + _PROP_COLUMNS[1:]
    # Mutable columns refreshed on conflict — everything except the
    # identity columns. suburb is part of the conflict key now: the old
    # global (normalized_address) key let an upload for suburb B steal a
    # same-named street from suburb A's report (upload_id/suburb/scores
    # overwritten, row silently gone from A). Scoping the key per suburb
    # keeps the re-upload refresh semantics within a suburb only.
    update_cols = ['upload_id'] + [c for c in _PROP_COLUMNS[1:] if c != 'suburb']

    def row_values(r):
        # Coerce empty-string normalized_address to NULL so multiple
        # bad-address rows don't trip the (now non-partial) unique index.
        norm = normalize_address(r['address']) or None
        vals = [upload_id, r['address'], norm]
        for c in _PROP_COLUMNS[1:]:
            v = r.get(c)
            if c == 'suburb' and not (str(v).strip() if v is not None else ''):
                # NULL suburb would never hit the composite conflict key
                # → duplicate rows on re-upload. Fall back to the
                # upload's suburb.
                v = default_suburb
            vals.append(v)
        return tuple(vals)

    if USE_POSTGRES:
        from psycopg2.extras import execute_values
        set_clause = ', '.join(f"{c} = EXCLUDED.{c}" for c in update_cols)
        sql = (
            f"INSERT INTO hot_vendor_properties ({', '.join(cols)}) "
            f"VALUES %s "
            f"ON CONFLICT (suburb, normalized_address) DO UPDATE SET "
            f"{set_clause}, last_updated_at = CURRENT_TIMESTAMP"
        )
        cur = conn._conn.cursor()
        try:
            execute_values(cur, sql, [row_values(r) for r in rows], page_size=500)
        finally:
            cur.close()
    else:
        # SQLite 3.24+ supports the same ON CONFLICT … DO UPDATE syntax.
        set_clause = ', '.join(f"{c} = excluded.{c}" for c in update_cols)
        sql = (
            f"INSERT INTO hot_vendor_properties ({', '.join(cols)}) "
            f"VALUES ({', '.join(['?'] * len(cols))}) "
            f"ON CONFLICT(suburb, normalized_address) DO UPDATE SET "
            f"{set_clause}, last_updated_at = datetime('now')"
        )
        conn._conn.executemany(sql, [list(row_values(r)) for r in rows])


def _fetch_status_map(conn, normalized_addresses):
    """Return {normalized_address: (status, note, phone, callback_date)}."""
    if not normalized_addresses:
        return {}
    addrs = [a for a in normalized_addresses if a]
    if not addrs:
        return {}
    placeholders = ','.join(['?'] * len(addrs))
    rows = conn.execute(
        f"SELECT normalized_address, status, note, phone, callback_date "
        f"FROM hot_vendor_property_status "
        f"WHERE normalized_address IN ({placeholders})",
        addrs
    ).fetchall()
    out = {}
    for r in rows:
        d = dict(r)
        out[d['normalized_address']] = (
            d.get('status') or '', d.get('note') or '',
            d.get('phone') or '', d.get('callback_date') or '',
        )
    return out


def _attach_user_status(conn, properties):
    """Mutate `properties` to include `user_status`, `user_note`, `phone`,
    `callback_date`."""
    addrs = [normalize_address(p.get('address') or '') for p in properties]
    status_map = _fetch_status_map(conn, addrs)
    for p, na in zip(properties, addrs):
        s, n, ph, cb = status_map.get(na, ('', '', '', ''))
        p['user_status'] = s
        p['user_note'] = n
        p['phone'] = ph
        p['callback_date'] = cb


def _build_upload_payload(conn, upload_id):
    """Score-csv-shaped JSON for a saved upload. Used by the Excel
    rebuild AND the UI hydration on mount, so the table sticks even
    when the user closes the browser. Returns None on missing id."""
    upload = conn.execute(
        "SELECT * FROM hot_vendor_uploads WHERE id = ?", (upload_id,)
    ).fetchone()
    if not upload:
        return None

    order_clause = ("ORDER BY final_score DESC NULLS LAST, address ASC"
                    if USE_POSTGRES else "ORDER BY final_score DESC, address ASC")
    props_rows = conn.execute(
        f"SELECT * FROM hot_vendor_properties WHERE upload_id = ? {order_clause}",
        (upload_id,)
    ).fetchall()

    upload_d = dict(upload)
    meta_raw = upload_d.get('metadata')
    try:
        meta = json.loads(meta_raw) if meta_raw else {}
    except (TypeError, ValueError):
        meta = {}

    properties = []
    for i, p in enumerate(props_rows, 1):
        d = dict(p)
        properties.append({
            'rank': d.get('rank') or i,
            'address': d.get('address'),
            'type': d.get('type'),
            'bedrooms': d.get('bedrooms'),
            'bathrooms': d.get('bathrooms'),
            'last_sale_price': d.get('last_sale_price'),
            'owner_purchase_price': d.get('owner_purchase_price'),
            'owner_purchase_date': d.get('owner_purchase_date'),
            'holding_years': d.get('holding_years'),
            'sales_count': d.get('sales_count'),
            'owner_gain_dollars': d.get('owner_gain_dollars'),
            'owner_gain_pct': d.get('owner_gain_pct'),
            'cagr': d.get('cagr'),
            'estimated_value': d.get('estimated_value'),
            'potential_profit': d.get('potential_profit'),
            'potential_profit_pct': d.get('potential_profit_pct'),
            'hold_score': d.get('hold_score'),
            'type_score': d.get('type_score'),
            'gain_score': d.get('gain_score'),
            'cagr_score': d.get('cagr_score'),
            'freq_score': d.get('freq_score'),
            'prof_score': d.get('prof_score'),
            'final_score': d.get('final_score'),
            'category': d.get('category'),
            'current_owner': d.get('current_owner'),
            'agency': d.get('agency'),
            'agent': d.get('agent'),
            'suburb': d.get('suburb'),
        })

    _attach_user_status(conn, properties)

    expiry = _expiry_fields(upload_d.get('uploaded_at'))
    return {
        'upload_id': upload_id,
        'id': upload_id,
        'suburb': upload_d.get('suburb') or 'UNKNOWN',
        'uploaded_at': str(upload_d.get('uploaded_at') or ''),
        'expires_at': expiry['expires_at'],
        'days_remaining': expiry['days_remaining'],
        'is_expired': expiry['is_expired'],
        'filename': upload_d.get('filename') or '',
        'today': meta.get('today', ''),
        'raw_count': meta.get('raw_count', len(properties)),
        'kept_count': meta.get('kept_count', len(properties)),
        'excluded_count': meta.get('excluded_count', 0),
        'profile': meta.get('profile', {
            'median_hold': upload_d.get('median_holding_years') or 0,
            'pct_long_hold': 0, 'pct_high_gain': 0, 'pct_1sale': 0,
            'med_price': 0, 'median_gain_pct': 0,
            'is_premium': False, 'is_mature': False, 'is_high_gain': False,
        }),
        'weights': meta.get('weights', {
            'hold': 0.50, 'type': 0.15, 'gain': 0.20,
            'cagr': 0.10, 'freq': 0.05, 'profit': 0.05,
        }),
        'rationale': meta.get('rationale', []),
        'q_hot': meta.get('q_hot', 80),
        'q_warm': meta.get('q_warm', 60),
        'q_medium': meta.get('q_medium', 40),
        'median_m2_house': meta.get('median_m2_house', 0),
        'median_m2_apt': meta.get('median_m2_apt', 0),
        'properties': properties,
    }


def register_hot_vendors_routes(app):

    # ------------------------------------------------------------------
    # NEW: backend pipeline — upload raw CSV, get scored result back
    # ------------------------------------------------------------------
    def _score_csv_worker(job_id, file_bytes, filename, suburb_override, agency, uploaded_by, allowed_names):
        """Background worker — heavy lifting for big suburbs (Ellenbrook).
        Updates job state at each stage so the frontend can show progress.

        `allowed_names` is the caller's scope captured in the request
        handler (None for admin, set of lowercased suburb names for
        regular users). Enforced after scoring detects the suburb so a
        user can't side-load a CSV for a suburb they don't own by
        omitting ?suburb=."""
        t0 = time.time()
        try:
            size_mb = len(file_bytes) / (1024 * 1024)
            logger.info(f"[score-csv {job_id}] start — {filename} {size_mb:.2f} MB")
            _hv_job_set(job_id, status='running', stage=f'Parsing CSV ({size_mb:.1f} MB)…')
            from hot_vendor_scoring import score_csv as run_pipeline
            t_score_start = time.time()
            result = run_pipeline(file_bytes, suburb=suburb_override)
            logger.info(f"[score-csv {job_id}] scoring took "
                        f"{time.time() - t_score_start:.1f}s "
                        f"({len(result.get('properties') or [])} rows)")
            # Scope enforcement post-detection: if no suburb_override was
            # supplied, the scorer pulled the suburb from the CSV content
            # — make sure the caller is allowed to write to it before
            # any DB rows are created.
            if suburb_override is None and allowed_names is not None:
                detected = (result.get('suburb') or '').strip().lower()
                if not detected or detected not in allowed_names:
                    _hv_job_set(
                        job_id, status='error',
                        error='Detected suburb is not in your allowed list. '
                              'Re-upload with ?suburb=<one of your suburbs>.'
                    )
                    logger.warning(
                        f"[score-csv {job_id}] blocked — detected '{detected}' not in scope"
                    )
                    return

            _hv_job_set(job_id, stage=f"Coercing {len(result['properties'])} rows…")
            rows = [_coerce_property_row(p) for p in result['properties']]
            metadata = {
                'profile': result['profile'],
                'weights': result['weights'],
                'rationale': result['rationale'],
                'thresholds': result['thresholds'],
                'q_hot': result['q_hot'],
                'q_warm': result['q_warm'],
                'q_medium': result['q_medium'],
                'median_m2_house': result['median_m2_house'],
                'median_m2_apt': result['median_m2_apt'],
                'today': result['today'],
                'raw_count': result['raw_count'],
                'kept_count': result['kept_count'],
                'excluded_count': result['excluded_count'],
                'excluded': result['excluded'],
            }
            meta = {
                'agency': agency,
                'uploaded_by': uploaded_by,
                'suburb': result['suburb'],
                'filename': filename,
                'row_count': len(rows),
                'median_holding_years': result['profile'].get('median_hold'),
                'metadata': json.dumps(metadata),
            }

            _hv_job_set(job_id, stage=f'Saving {len(rows)} rows to database…')
            t_db_start = time.time()
            conn = get_db()
            try:
                upload_id = _create_upload_row(conn, meta)
                _insert_property_rows(conn, upload_id, rows,
                                      default_suburb=meta.get('suburb'))
                conn.commit()
                _attach_user_status(conn, result['properties'])
            finally:
                try:
                    conn.close()
                except Exception:
                    logger.exception(f"[score-csv {job_id}] conn.close() failed (non-fatal)")
            logger.info(f"[score-csv {job_id}] DB persist took {time.time() - t_db_start:.1f}s")

            total = time.time() - t0
            logger.info(f"[score-csv {job_id}] DONE in {total:.1f}s — upload_id={upload_id}")
            _hv_job_set(
                job_id,
                status='done',
                stage='Done',
                result={'upload_id': upload_id, 'id': upload_id, **result},
            )
        except Exception as e:
            logger.exception(f"[score-csv job {job_id}] failed after {time.time() - t0:.1f}s")
            _hv_job_set(job_id, status='error', error=f'{type(e).__name__}: {e}')


    @app.route('/api/hot-vendors/score-csv', methods=['POST'])
    def score_csv_upload():
        """Async upload — returns 202 + job_id immediately. Frontend polls
        /api/hot-vendors/score-csv/job/<id> until status=done|error."""
        if 'file' not in request.files:
            return jsonify({'error': 'No file uploaded — use multipart "file" field'}), 400
        file = request.files['file']
        if not file or file.filename == '':
            return jsonify({'error': 'Empty file'}), 400

        # Read into memory now — request scope ends as soon as we return,
        # so the file stream is gone by the time the worker thread runs.
        file_bytes = file.read()
        filename = file.filename
        suburb_override = (request.form.get('suburb') or '').strip() or None
        agency = (request.form.get('agency') or '').strip() or None
        uploaded_by = (request.form.get('uploaded_by') or '').strip() or None

        if suburb_override and not user_can_access_suburb(suburb_override):
            return jsonify({'error': 'Suburb not in your allowed list'}), 403

        # Capture the caller's scope while we still have the request
        # context — the worker thread runs detached and can't read
        # request headers anymore.
        _user, allowed_names = get_user_allowed_suburb_names()

        _hv_jobs_purge_expired()
        job_id = uuid.uuid4().hex[:12]
        _hv_job_set(job_id, status='running', stage='Queued', filename=filename,
                    user_id=(_user or {}).get('id'))
        threading.Thread(
            target=_score_csv_worker,
            args=(job_id, file_bytes, filename, suburb_override, agency, uploaded_by, allowed_names),
            daemon=True,
        ).start()
        logger.info(f"[score-csv] queued job {job_id} for {filename}")
        return jsonify({'job_id': job_id, 'status': 'running'}), 202


    @app.route('/api/hot-vendors/score-csv/job/<job_id>', methods=['GET'])
    def score_csv_job_status(job_id):
        job = _hv_job_get(job_id)
        if job and not _job_visible(job):
            job = None
        if not job:
            return jsonify({
                'error': 'Job not found — server may have restarted. Re-upload the CSV.',
                'status': 'lost',
            }), 404
        # Echo a slim view; the result blob is only included on success.
        out = {
            'status': job.get('status'),
            'stage': job.get('stage'),
            'filename': job.get('filename'),
        }
        if job.get('status') == 'done' and job.get('result'):
            out['result'] = job['result']
        if job.get('status') == 'error':
            out['error'] = job.get('error')
        return jsonify(out)


    # ------------------------------------------------------------------
    # NEW: PATCH user-status for an address (UI dropdown writes here)
    # ------------------------------------------------------------------
    @app.route('/api/hot-vendors/status', methods=['PATCH'])
    def patch_status():
        body = request.get_json(silent=True) or {}
        addr = (body.get('address') or '').strip()
        status = (body.get('status') or '').strip().lower() or None
        # note follows the same key-presence contract as callback_date:
        # the UI's status dropdown sends {address, status} only, and the
        # unconditional `note = EXCLUDED.note` upsert was silently wiping
        # the agent's saved note (note=None) on every status click.
        has_note = 'note' in body
        note = (body.get('note') or '').strip() or None
        # Snooze — "call back on…" outcome. Only touched when the key is
        # present in the body: sending callback_date=null/'' clears it,
        # omitting the key preserves it (so a note edit can't kill a snooze).
        has_callback = 'callback_date' in body
        callback_date = (body.get('callback_date') or '').strip() or None

        if not addr:
            return jsonify({'error': 'address required'}), 400
        if status not in _VALID_STATUSES:
            return jsonify({
                'error': 'invalid status — use one of: contacted, no_answer, listed, pending, declined, or empty',
            }), 400
        if callback_date is not None:
            try:
                datetime.strptime(callback_date, '%Y-%m-%d')
            except ValueError:
                return jsonify({'error': 'callback_date must be YYYY-MM-DD'}), 400

        def _resolve_sticky(conn, norm):
            """Resolve note + callback_date under the key-presence
            contract: keys absent from the body keep their stored value."""
            if has_note and has_callback:
                return note, callback_date
            row = conn.execute(
                "SELECT note, callback_date FROM hot_vendor_property_status "
                "WHERE normalized_address = ?", (norm,)
            ).fetchone()
            d = dict(row) if row else {}
            nt = note if has_note else ((d.get('note') or '').strip() or None)
            cb = callback_date if has_callback else (d.get('callback_date') or None)
            return nt, cb

        norm = normalize_address(addr)
        if not norm:
            return jsonify({'error': 'address normalises to empty'}), 400

        conn = get_db()
        suburb_rows = conn.execute(
            "SELECT DISTINCT u.suburb FROM hot_vendor_properties p "
            "JOIN hot_vendor_uploads u ON p.upload_id = u.id "
            "WHERE p.normalized_address = ?",
            (norm,)
        ).fetchall()
        owning = [r['suburb'] for r in suburb_rows if r['suburb']]
        if not owning or not any(user_can_access_suburb(s) for s in owning):
            conn.close()
            return jsonify({'error': 'Not authorised for that property'}), 403
        try:
            if status is None:
                # Clear ONLY the status — never the whole row. phone, note
                # and callback_date live in the same row but are owned by
                # other endpoints; a DELETE here silently wiped the agent's
                # hand-typed owner phone just for resetting a call outcome.
                conn.execute(
                    "UPDATE hot_vendor_property_status "
                    "SET status = NULL, updated_at = " +
                    ("CURRENT_TIMESTAMP" if USE_POSTGRES else "datetime('now')") +
                    " WHERE normalized_address = ?",
                    (norm,)
                )
            else:
                nt, cb = _resolve_sticky(conn, norm)
                if USE_POSTGRES:
                    conn.execute(
                        "INSERT INTO hot_vendor_property_status "
                        "(normalized_address, status, note, callback_date, updated_at) "
                        "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) "
                        "ON CONFLICT (normalized_address) DO UPDATE SET "
                        "status = EXCLUDED.status, note = EXCLUDED.note, "
                        "callback_date = EXCLUDED.callback_date, "
                        "updated_at = CURRENT_TIMESTAMP",
                        (norm, status, nt, cb)
                    )
                else:
                    conn.execute(
                        "INSERT INTO hot_vendor_property_status "
                        "(normalized_address, status, note, callback_date, updated_at) "
                        "VALUES (?, ?, ?, ?, datetime('now')) "
                        "ON CONFLICT(normalized_address) DO UPDATE SET "
                        "status = excluded.status, note = excluded.note, "
                        "callback_date = excluded.callback_date, "
                        "updated_at = datetime('now')",
                        (norm, status, nt, cb)
                    )
            conn.commit()
        finally:
            conn.close()

        return jsonify({
            'address': addr,
            'normalized_address': norm,
            'status': status or '',
            'note': (note if has_note else None) or '',
            'callback_date': (callback_date if has_callback else None) or '',
        })


    # ------------------------------------------------------------------
    # PATCH free-text note for an address — independent of status so the
    # agent can scribble a note without committing to a category. Uses
    # the same hot_vendor_property_status table (note column already
    # there) so notes survive across re-uploads keyed on normalized_addr.
    # ------------------------------------------------------------------
    @app.route('/api/hot-vendors/note', methods=['PATCH'])
    def patch_note():
        body = request.get_json(silent=True) or {}
        addr = (body.get('address') or '').strip()
        note = (body.get('note') or '').strip()
        if not addr:
            return jsonify({'error': 'address required'}), 400
        norm = normalize_address(addr)
        if not norm:
            return jsonify({'error': 'address normalises to empty'}), 400

        conn = get_db()
        suburb_rows = conn.execute(
            "SELECT DISTINCT u.suburb FROM hot_vendor_properties p "
            "JOIN hot_vendor_uploads u ON p.upload_id = u.id "
            "WHERE p.normalized_address = ?",
            (norm,)
        ).fetchall()
        owning = [r['suburb'] for r in suburb_rows if r['suburb']]
        if not owning or not any(user_can_access_suburb(s) for s in owning):
            conn.close()
            return jsonify({'error': 'Not authorised for that property'}), 403
        try:
            if USE_POSTGRES:
                conn.execute(
                    "INSERT INTO hot_vendor_property_status "
                    "(normalized_address, note, updated_at) "
                    "VALUES (?, ?, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (normalized_address) DO UPDATE SET "
                    "note = EXCLUDED.note, updated_at = CURRENT_TIMESTAMP",
                    (norm, note or None)
                )
            else:
                # SQLite — preserve any existing status field on the row.
                existing = conn.execute(
                    "SELECT 1 FROM hot_vendor_property_status WHERE normalized_address = ?",
                    (norm,)
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE hot_vendor_property_status SET note = ?, "
                        "updated_at = datetime('now') WHERE normalized_address = ?",
                        (note or None, norm)
                    )
                else:
                    conn.execute(
                        "INSERT INTO hot_vendor_property_status "
                        "(normalized_address, note, updated_at) "
                        "VALUES (?, ?, datetime('now'))",
                        (norm, note or None)
                    )
            conn.commit()
        finally:
            try: conn.close()
            except Exception: pass
        return jsonify({'normalized_address': norm, 'note': note or ''})


    # ------------------------------------------------------------------
    # PATCH manual phone number for an address. RP Data exports don't carry
    # owner contact, so the operator can type it once and it sticks (same
    # hot_vendor_property_status row, keyed on normalized address).
    # ------------------------------------------------------------------
    @app.route('/api/hot-vendors/phone', methods=['PATCH'])
    def patch_phone():
        body = request.get_json(silent=True) or {}
        addr = (body.get('address') or '').strip()
        phone = (body.get('phone') or '').strip()
        if not addr:
            return jsonify({'error': 'address required'}), 400
        norm = normalize_address(addr)
        if not norm:
            return jsonify({'error': 'address normalises to empty'}), 400

        conn = get_db()
        suburb_rows = conn.execute(
            "SELECT DISTINCT u.suburb FROM hot_vendor_properties p "
            "JOIN hot_vendor_uploads u ON p.upload_id = u.id "
            "WHERE p.normalized_address = ?",
            (norm,)
        ).fetchall()
        owning = [r['suburb'] for r in suburb_rows if r['suburb']]
        if not owning or not any(user_can_access_suburb(s) for s in owning):
            conn.close()
            return jsonify({'error': 'Not authorised for that property'}), 403
        try:
            if USE_POSTGRES:
                conn.execute(
                    "INSERT INTO hot_vendor_property_status "
                    "(normalized_address, phone, updated_at) "
                    "VALUES (?, ?, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (normalized_address) DO UPDATE SET "
                    "phone = EXCLUDED.phone, updated_at = CURRENT_TIMESTAMP",
                    (norm, phone or None)
                )
            else:
                existing = conn.execute(
                    "SELECT 1 FROM hot_vendor_property_status WHERE normalized_address = ?",
                    (norm,)
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE hot_vendor_property_status SET phone = ?, "
                        "updated_at = datetime('now') WHERE normalized_address = ?",
                        (phone or None, norm)
                    )
                else:
                    conn.execute(
                        "INSERT INTO hot_vendor_property_status "
                        "(normalized_address, phone, updated_at) "
                        "VALUES (?, ?, datetime('now'))",
                        (norm, phone or None)
                    )
            conn.commit()
        finally:
            try: conn.close()
            except Exception: pass
        return jsonify({'normalized_address': norm, 'phone': phone or ''})


    # ------------------------------------------------------------------
    # POST a contacts spreadsheet (names / addresses / phone numbers) and
    # merge it into the scored Hot Vendors list by address. Same model as
    # the official RP-Data import: _read_rows (csv/xlsx) + automatic
    # column detection by header aliases; when headers are ambiguous and
    # ANTHROPIC_API_KEY is configured, Claude maps them (heuristics are
    # always the fallback — the import never depends on the API).
    # ------------------------------------------------------------------
    CONTACT_ALIASES = {
        'address': ['address', 'property address', 'street address', 'site address', 'adresse', 'property'],
        'suburb': ['suburb', 'locality', 'city', 'town'],
        'owner': ['owner', 'owner name', 'name', 'contact', 'contact name', 'vendor', 'vendor name',
                  'full name', 'owner 1', 'owner1'],
        'phone': ['phone', 'phone number', 'mobile', 'mobile number', 'telephone', 'tel', 'contact number',
                  'ph', 'cell', 'owner phone'],
    }

    def _detect_contact_columns(header):
        norm_h = [(h or '').strip().lower() for h in header]
        out = {}
        for canonical, aliases in CONTACT_ALIASES.items():
            for alias in aliases:
                if alias in norm_h:
                    out[canonical] = norm_h.index(alias)
                    break
        return out

    def _ai_map_contact_columns(header):
        """Ask Claude to map ambiguous headers → canonical fields. Returns
        a {canonical: index} dict or None. Never raises; heuristics remain
        the source of truth when this returns nothing usable."""
        try:
            from signals.brief_builder import generate_text
            cols = [str(h or '')[:60] for h in header][:40]
            text = generate_text(
                'You map spreadsheet column headers to canonical fields. '
                'Reply with ONLY a JSON object, no prose.',
                'Headers (0-indexed): ' + json.dumps(cols) +
                '\nMap to canonical fields address, suburb, owner, phone. '
                'Reply as {"address": <index or null>, "suburb": ..., '
                '"owner": ..., "phone": ...} using null when absent.',
                max_tokens=200, timeout=15,
            )
            if not text:
                return None
            m = json.loads(text[text.index('{'):text.rindex('}') + 1])
            out = {}
            for k in ('address', 'suburb', 'owner', 'phone'):
                v = m.get(k)
                if isinstance(v, int) and 0 <= v < len(header):
                    out[k] = v
            return out if 'address' in out else None
        except Exception:
            logger.exception("AI column mapping failed (falling back to heuristics)")
            return None

    @app.route('/api/hot-vendors/import-contacts', methods=['POST'])
    def import_contacts():
        _user, allowed_names = get_user_allowed_suburb_names()
        if _user is None:
            return jsonify({'error': 'Unauthenticated'}), 401
        if 'file' not in request.files:
            return jsonify({'error': 'No file uploaded. Use multipart field "file".'}), 400
        f = request.files['file']
        if not f.filename:
            return jsonify({'error': 'Empty filename'}), 400

        from import_api import _read_rows
        rows, err = _read_rows(f)
        if err:
            return jsonify({'error': err}), 400
        rows = [r for r in (rows or []) if r and any(str(c or '').strip() for c in r)]
        if not rows:
            return jsonify({'error': 'File is empty'}), 400

        # Header detection — scan the first rows for one that maps at
        # least address + (phone or owner); AI assist if heuristics fail.
        used_ai = False
        header_idx, mapping = -1, {}
        for i in range(min(10, len(rows))):
            m = _detect_contact_columns(rows[i])
            if 'address' in m and ('phone' in m or 'owner' in m):
                header_idx, mapping = i, m
                break
        if header_idx < 0:
            ai = _ai_map_contact_columns(rows[0])
            if ai:
                header_idx, mapping, used_ai = 0, ai, True
        if header_idx < 0 or 'address' not in mapping:
            return jsonify({
                'error': "Could not find the address column. Make sure the "
                         "sheet has headers like Address / Owner / Phone.",
                'first_row_seen': [str(c) for c in rows[0][:10]],
            }), 400

        def cell(row, key):
            idx = mapping.get(key)
            if idx is None or idx >= len(row):
                return ''
            v = str(row[idx] or '').strip()
            return '' if v == '-' else v

        conn = get_db()
        try:
            # Pre-fetch scored properties (normalized_address → suburb)
            # so matching + scope checks are in-memory, not per-row queries.
            prop_rows = conn.execute(
                "SELECT p.normalized_address, u.suburb "
                "FROM hot_vendor_properties p "
                "JOIN hot_vendor_uploads u ON u.id = p.upload_id "
                "WHERE p.normalized_address IS NOT NULL AND p.normalized_address != ''"
            ).fetchall()
            prop_suburb = {}
            for r in prop_rows:
                d = dict(r)
                prop_suburb.setdefault(d['normalized_address'], d['suburb'])

            # Rows with an empty current_owner, counted per norm — lets the
            # loop below stay purely in-memory and keeps owners_filled
            # exact without per-row UPDATE round-trips (2-3k contacts were
            # 4-6k sequential Neon round-trips → worker timeout → text 500).
            owner_empty_counts = {}
            for r in conn.execute(
                "SELECT normalized_address AS na, COUNT(*) AS n "
                "FROM hot_vendor_properties "
                "WHERE (current_owner IS NULL OR current_owner = '') "
                "AND normalized_address IS NOT NULL AND normalized_address != '' "
                "GROUP BY normalized_address"
            ).fetchall():
                d = dict(r)
                owner_empty_counts[d['na']] = d['n']

            matched = phones_saved = owners_filled = unmatched = skipped_scope = 0
            unmatched_sample = []
            phone_map = {}   # norm → phone (last row wins, like the per-row UPDATEs did)
            owner_map = {}   # norm → owner (first row wins — fill-empty-only)
            for row in rows[header_idx + 1:]:
                addr = cell(row, 'address')
                if not addr:
                    continue
                phone = cell(row, 'phone')
                owner = cell(row, 'owner')
                if not phone and not owner:
                    continue
                norm = normalize_address(addr)
                if not norm:
                    continue
                suburb = prop_suburb.get(norm)
                if suburb is None:
                    unmatched += 1
                    if len(unmatched_sample) < 10:
                        unmatched_sample.append(addr)
                    continue
                if allowed_names is not None and (suburb or '').strip().lower() not in {
                        s.lower() for s in allowed_names}:
                    skipped_scope += 1
                    continue
                matched += 1
                if phone:
                    phone_map[norm] = phone
                    phones_saved += 1
                if owner and norm in owner_empty_counts and norm not in owner_map:
                    # Fill only where RP Data had no owner — never overwrite
                    # title data with a spreadsheet.
                    owner_map[norm] = owner
                    owners_filled += owner_empty_counts[norm]

            # Flush in 1-2 round-trips instead of O(rows).
            if phone_map:
                pairs = list(phone_map.items())
                if USE_POSTGRES:
                    from psycopg2.extras import execute_values
                    cur = conn._conn.cursor()
                    try:
                        execute_values(
                            cur,
                            "INSERT INTO hot_vendor_property_status "
                            "(normalized_address, phone, updated_at) VALUES %s "
                            "ON CONFLICT (normalized_address) DO UPDATE SET "
                            "phone = EXCLUDED.phone, updated_at = CURRENT_TIMESTAMP",
                            pairs,
                            template="(%s, %s, CURRENT_TIMESTAMP)",
                            page_size=500,
                        )
                    finally:
                        cur.close()
                else:
                    conn._conn.executemany(
                        "INSERT INTO hot_vendor_property_status "
                        "(normalized_address, phone, updated_at) "
                        "VALUES (?, ?, datetime('now')) "
                        "ON CONFLICT(normalized_address) DO UPDATE SET "
                        "phone = excluded.phone, updated_at = datetime('now')",
                        pairs,
                    )
            if owner_map:
                args = [(o, n) for n, o in owner_map.items()]
                if USE_POSTGRES:
                    from psycopg2.extras import execute_batch
                    cur = conn._conn.cursor()
                    try:
                        execute_batch(
                            cur,
                            "UPDATE hot_vendor_properties SET current_owner = %s "
                            "WHERE normalized_address = %s "
                            "AND (current_owner IS NULL OR current_owner = '')",
                            args,
                            page_size=500,
                        )
                    finally:
                        cur.close()
                else:
                    conn._conn.executemany(
                        "UPDATE hot_vendor_properties SET current_owner = ? "
                        "WHERE normalized_address = ? "
                        "AND (current_owner IS NULL OR current_owner = '')",
                        args,
                    )
            conn.commit()
        except Exception:
            conn.rollback()
            logger.exception("import-contacts failed")
            return jsonify({'error': 'Import failed — see server logs'}), 500
        finally:
            conn.close()

        return jsonify({
            'matched': matched,
            'phones_saved': phones_saved,
            'owners_filled': owners_filled,
            'unmatched': unmatched,
            'unmatched_sample': unmatched_sample,
            'skipped_scope': skipped_scope,
            'used_ai': used_ai,
            'mapping': mapping,
        })


    # ------------------------------------------------------------------
    # GET all per-address statuses (for hydrating the UI on a fresh load)
    # ------------------------------------------------------------------
    @app.route('/api/hot-vendors/statuses', methods=['GET'])
    def list_statuses():
        _user, allowed_names = get_user_allowed_suburb_names()
        conn = get_db()
        if allowed_names is None:
            rows = conn.execute(
                "SELECT normalized_address, status, note, updated_at "
                "FROM hot_vendor_property_status WHERE status IS NOT NULL"
            ).fetchall()
        elif not allowed_names:
            conn.close()
            return jsonify({'statuses': []})
        else:
            placeholders = ','.join(['?'] * len(allowed_names))
            rows = conn.execute(
                f"SELECT s.normalized_address, s.status, s.note, s.updated_at "
                f"FROM hot_vendor_property_status s "
                f"WHERE s.status IS NOT NULL "
                f"AND EXISTS ("
                f"  SELECT 1 FROM hot_vendor_properties p "
                f"  JOIN hot_vendor_uploads u ON p.upload_id = u.id "
                f"  WHERE p.normalized_address = s.normalized_address "
                f"  AND LOWER(u.suburb) IN ({placeholders})"
                f")",
                list(allowed_names)
            ).fetchall()
        conn.close()
        return jsonify({'statuses': [dict(r) for r in rows]})


    # ------------------------------------------------------------------
    # GET list of past uploads (one row per suburb, latest first).
    # Used by HotVendorScoring on mount so previously-uploaded reports
    # rehydrate without forcing the user to re-upload the CSV.
    # ------------------------------------------------------------------
    @app.route('/api/hot-vendors/uploads', methods=['GET'])
    def list_uploads():
        _, allowed_names = get_user_allowed_suburb_names()
        conn = get_db()
        if USE_POSTGRES:
            rows = conn.execute("""
                SELECT DISTINCT ON (suburb)
                    id, suburb, filename, row_count, uploaded_at,
                    agency, uploaded_by
                FROM hot_vendor_uploads
                WHERE suburb IS NOT NULL AND suburb <> ''
                ORDER BY suburb, uploaded_at DESC
            """).fetchall()
        else:
            rows = conn.execute("""
                SELECT u.id, u.suburb, u.filename, u.row_count,
                       u.uploaded_at, u.agency, u.uploaded_by
                FROM hot_vendor_uploads u
                INNER JOIN (
                    SELECT suburb, MAX(uploaded_at) AS max_at
                    FROM hot_vendor_uploads
                    WHERE suburb IS NOT NULL AND suburb <> ''
                    GROUP BY suburb
                ) m ON u.suburb = m.suburb AND u.uploaded_at = m.max_at
                ORDER BY u.uploaded_at DESC
            """).fetchall()
        conn.close()
        out = []
        for r in rows:
            d = dict(r)
            sub = (d.get('suburb') or '').strip().lower()
            if allowed_names is not None and sub not in allowed_names:
                continue
            entry = {
                'id': d.get('id'),
                'suburb': d.get('suburb'),
                'filename': d.get('filename'),
                'row_count': d.get('row_count'),
                'uploaded_at': str(d.get('uploaded_at') or ''),
                'agency': d.get('agency'),
                'uploaded_by': d.get('uploaded_by'),
            }
            entry.update(_expiry_fields(d.get('uploaded_at')))
            out.append(entry)
        return jsonify({'uploads': out})


    # ------------------------------------------------------------------
    # GET a single upload's full scored payload (same shape as score-csv
    # response, minus the persist_error key). Frontend uses this to
    # restore an existing upload without re-running the pipeline.
    # ------------------------------------------------------------------
    @app.route('/api/hot-vendors/uploads/<int:upload_id>', methods=['GET'])
    def get_upload(upload_id):
        conn = get_db()
        try:
            payload = _build_upload_payload(conn, upload_id)
        finally:
            conn.close()
        if not payload:
            return jsonify({'error': 'Upload not found'}), 404
        if not user_can_access_suburb(payload.get('suburb')):
            return jsonify({'error': 'Not authorised for that suburb'}), 403
        return jsonify(payload)


    # ------------------------------------------------------------------
    # Async Excel build — POST starts a job, GET status, GET file once done.
    # Synchronous /excel route below kept as a fallback for tiny suburbs.
    # ------------------------------------------------------------------
    def _excel_worker(job_id, upload_id):
        try:
            _hv_excel_set(job_id, status='running', stage='Loading data…')
            from hot_vendor_excel import build_workbook, workbook_filename
            conn = get_db()
            try:
                result = _build_upload_payload(conn, upload_id)
            finally:
                try:
                    conn.close()
                except Exception:
                    logger.exception(f"[Excel job {job_id}] conn.close() failed (non-fatal)")
            if not result:
                _hv_excel_set(job_id, status='error', error='Upload not found')
                return
            suburb = result.get('suburb', 'report')
            n_props = len(result.get('properties') or [])
            _hv_excel_set(job_id, stage=f'Building workbook ({n_props} rows)…')
            logger.info(f"[Excel job {job_id}] building for {suburb} ({n_props} rows)")
            t = time.time()
            buf = build_workbook(result)
            buf.seek(0)
            file_bytes = buf.read()
            try:
                fname = workbook_filename(suburb)
            except Exception:
                fname = f"hot-vendors-{suburb}.xlsx"
            logger.info(
                f"[Excel job {job_id}] DONE in {time.time() - t:.1f}s "
                f"({len(file_bytes)} bytes) — {fname}"
            )
            _hv_excel_set(
                job_id, status='done', stage='Done',
                file_bytes=file_bytes, filename=fname,
            )
        except Exception as e:
            logger.exception(f"[Excel job {job_id}] failed")
            _hv_excel_set(job_id, status='error', error=f'{type(e).__name__}: {e}')


    @app.route('/api/hot-vendors/uploads/<int:upload_id>/excel-job', methods=['POST'])
    def excel_job_start(upload_id):
        conn = get_db()
        row = conn.execute(
            "SELECT uploaded_at, suburb FROM hot_vendor_uploads WHERE id = ?",
            (upload_id,)
        ).fetchone()
        conn.close()
        # SECURITY: scope-gate before queuing — upload_id is enumerable,
        # so this is the entry point that must reject cross-tenant access
        # (the resulting job_id is random and only reachable after this).
        if not row:
            return jsonify({'error': 'Upload not found'}), 404
        if not user_can_access_suburb(dict(row).get('suburb')):
            return jsonify({'error': 'Not authorised for that suburb'}), 403
        # Age never blocks export — an older RP Data export on long-hold
        # owners is still useful. The days_remaining/is_expired fields are
        # still returned for the UI's soft freshness note, but they gate
        # nothing here (product decision 08/07/2026).
        _hv_excel_purge_expired()
        job_id = uuid.uuid4().hex[:12]
        _hv_excel_set(job_id, status='running', stage='Queued', upload_id=upload_id,
                      user_id=(get_current_user() or {}).get('id'))
        threading.Thread(
            target=_excel_worker, args=(job_id, upload_id), daemon=True,
        ).start()
        logger.info(f"[Excel] queued job {job_id} for upload_id={upload_id}")
        return jsonify({'job_id': job_id, 'status': 'running'}), 202


    @app.route('/api/hot-vendors/excel-job/<job_id>', methods=['GET'])
    def excel_job_status(job_id):
        job = _hv_excel_get(job_id)
        if job and not _job_visible(job):
            job = None
        if not job:
            return jsonify({
                'status': 'lost',
                'error': 'Job not found — server may have restarted',
            }), 404
        return jsonify({
            'status': job.get('status'),
            'stage': job.get('stage'),
            'filename': job.get('filename'),
            'error': job.get('error'),
            'has_file': bool(job.get('file_bytes')),
        })


    @app.route('/api/hot-vendors/excel-job/<job_id>/file', methods=['GET'])
    def excel_job_file(job_id):
        job = _hv_excel_get(job_id)
        if job and not _job_visible(job):
            job = None
        if not job:
            return jsonify({'error': 'Job not found'}), 404
        if not job.get('file_bytes'):
            return jsonify({'error': 'File not ready', 'status': job.get('status')}), 404
        # Defense-in-depth: the start route already gates, but re-check
        # the owning suburb here too (job carries the upload_id).
        up_id = job.get('upload_id')
        if up_id is not None:
            conn = get_db()
            r = conn.execute(
                "SELECT suburb FROM hot_vendor_uploads WHERE id = ?", (up_id,)
            ).fetchone()
            conn.close()
            if r and not user_can_access_suburb(dict(r).get('suburb')):
                return jsonify({'error': 'Not authorised for that suburb'}), 403
        from io import BytesIO
        return send_file(
            BytesIO(job['file_bytes']),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=job.get('filename', 'hot-vendors.xlsx'),
        )


    # ------------------------------------------------------------------
    # Excel report rebuild (sync — kept for tiny suburbs, large ones
    # should use the async /excel-job pattern above to avoid 502s).
    # ------------------------------------------------------------------
    @app.route('/api/hot-vendors/uploads/<int:upload_id>/excel', methods=['GET'])
    def download_excel(upload_id):
        logger.info(f"[Excel] Download requested for upload_id={upload_id}")
        conn = get_db()
        row = conn.execute(
            "SELECT uploaded_at FROM hot_vendor_uploads WHERE id = ?",
            (upload_id,)
        ).fetchone()
        conn.close()
        # Age never blocks export (see excel_job_start above).
        try:
            from hot_vendor_excel import build_workbook, workbook_filename
        except ImportError as e:
            logger.exception("hot_vendor_excel failed to import")
            return jsonify({'error': f'Excel generator unavailable: {e}'}), 500

        conn = get_db()
        result = _build_upload_payload(conn, upload_id)
        conn.close()
        if not result:
            logger.warning(f"[Excel] upload_id={upload_id} not found")
            return jsonify({'error': 'Upload not found'}), 404
        # SECURITY: scope-gate the export. upload_id is a sequential int,
        # so without this a non-admin could enumerate ids and pull
        # another agency's owner names/phones. Mirrors get_upload:801.
        if not user_can_access_suburb(result.get('suburb')):
            return jsonify({'error': 'Not authorised for that suburb'}), 403

        logger.info(f"[Excel] Building workbook: suburb={result.get('suburb')}, "
                    f"properties={len(result.get('properties') or [])}")
        try:
            buf = build_workbook(result)
        except Exception as e:
            logger.exception("Excel build failed")
            return jsonify({'error': f'Excel build failed: {type(e).__name__}: {e}'}), 500

        try:
            fname = workbook_filename(result['suburb'])
        except Exception as e:
            logger.exception("workbook_filename failed")
            fname = f"hot-vendors-{result.get('suburb', 'report')}.xlsx"
        logger.info(f"[Excel] Sending {fname}")

        return send_file(
            buf,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=fname,
        )


    # ------------------------------------------------------------------
    # LEGACY: pre-scored upload (kept for backward compat, optional)
    # ------------------------------------------------------------------
    @app.route('/api/hot-vendors/uploads', methods=['POST'])
    def create_upload():
        body = request.get_json(silent=True) or {}
        properties = body.get('properties') or []
        if not isinstance(properties, list) or not properties:
            return jsonify({'error': 'properties array is required'}), 400

        rows = [_coerce_property_row(p) for p in properties if (p.get('address') or '').strip()]
        if not rows:
            return jsonify({'error': 'no valid rows after coercion'}), 400

        # Scope gate — this legacy route had no ACL, so any authenticated
        # user could write hot-vendor rows for any suburb (and, via the
        # global normalized_address upsert, overwrite another tenant's
        # owners/scores). Require the caller to own the declared suburb.
        suburb = (body.get('suburb') or '').strip()
        if not suburb or not user_can_access_suburb(suburb):
            return jsonify({'error': 'Not authorised for that suburb'}), 403

        meta = {
            'agency': body.get('agency'),
            'uploaded_by': body.get('uploaded_by'),
            'suburb': suburb,
            'filename': body.get('filename'),
            'row_count': len(rows),
            'median_holding_years': body.get('median_holding_years'),
            'metadata': None,
        }

        conn = get_db()
        try:
            upload_id = _create_upload_row(conn, meta)
            _insert_property_rows(conn, upload_id, rows, default_suburb=suburb)
            conn.commit()
        finally:
            conn.close()

        return jsonify({'upload_id': upload_id, 'count': len(rows)}), 201


    @app.route('/api/hot-vendors/uploads/<int:upload_id>', methods=['DELETE'])
    def delete_upload(upload_id):
        conn = get_db()
        row = conn.execute(
            "SELECT suburb FROM hot_vendor_uploads WHERE id = ?", (upload_id,)
        ).fetchone()
        if row and not user_can_access_suburb(dict(row).get('suburb')):
            conn.close()
            return jsonify({'error': 'Not authorised for that suburb'}), 403
        conn.execute("DELETE FROM hot_vendor_uploads WHERE id = ?", (upload_id,))
        conn.commit()
        conn.close()
        return jsonify({'ok': True})


    @app.route('/api/hot-vendors/lookup', methods=['GET'])
    def lookup_by_address():
        addr = (request.args.get('address') or '').strip()
        if not addr:
            return jsonify({'error': 'address query param required'}), 400
        norm = normalize_address(addr)
        conn = get_db()
        row = conn.execute(
            "SELECT p.current_owner, p.final_score, p.category, p.holding_years, "
            "p.owner_purchase_date, p.owner_purchase_price, p.last_sale_price, "
            "u.suburb AS upload_suburb "
            "FROM hot_vendor_properties p "
            "JOIN hot_vendor_uploads u ON p.upload_id = u.id "
            "WHERE p.normalized_address = ? "
            "ORDER BY p.final_score DESC LIMIT 1",
            (norm,)
        ).fetchone()
        conn.close()
        if not row:
            return jsonify({'match': None})
        if not user_can_access_suburb(row['upload_suburb']):
            return jsonify({'error': 'Not authorised for that suburb'}), 403
        payload = dict(row)
        payload.pop('upload_suburb', None)
        return jsonify({'match': payload})


    @app.route('/api/hot-vendors/expiry-status', methods=['GET'])
    def expiry_status():
        """Lightweight per-suburb expiry summary so the UI can render
        warning banners without pulling the full uploads payload."""
        _, allowed_names = get_user_allowed_suburb_names()
        conn = get_db()
        if USE_POSTGRES:
            rows = conn.execute("""
                SELECT DISTINCT ON (suburb)
                    id, suburb, uploaded_at
                FROM hot_vendor_uploads
                WHERE suburb IS NOT NULL AND suburb <> ''
                ORDER BY suburb, uploaded_at DESC
            """).fetchall()
        else:
            rows = conn.execute("""
                SELECT u.id, u.suburb, u.uploaded_at
                FROM hot_vendor_uploads u
                INNER JOIN (
                    SELECT suburb, MAX(uploaded_at) AS max_at
                    FROM hot_vendor_uploads
                    WHERE suburb IS NOT NULL AND suburb <> ''
                    GROUP BY suburb
                ) m ON u.suburb = m.suburb AND u.uploaded_at = m.max_at
            """).fetchall()
        conn.close()
        out = []
        for r in rows:
            d = dict(r)
            sub = (d.get('suburb') or '').strip().lower()
            if allowed_names is not None and sub not in allowed_names:
                continue
            entry = {
                'id': d.get('id'),
                'suburb': d.get('suburb'),
                'uploaded_at': str(d.get('uploaded_at') or ''),
            }
            entry.update(_expiry_fields(d.get('uploaded_at')))
            out.append(entry)
        return jsonify({
            'uploads': out,
            'expiry_days': HV_EXPIRY_DAYS,
            'warn_threshold_days': HV_EXPIRY_WARN_DAYS,
        })
