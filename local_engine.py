#!/usr/bin/env python3
"""
Local SQLite Database, Direct Biometric Device Engine (ZKTeco port 4370),
ADMS/iClock Push Listener, Multi-Door Access Control & Employee Onboarding Engine.
Makes the local portal fully functional independently with local DB & local IPs,
while keeping automatic sync with the original easyWDMS portal when online.
"""

import os
import json
import sqlite3
import threading
import time
from datetime import datetime, date, timedelta

try:
    from zk import ZK
    from zk.user import User as ZKUser
    from zk.finger import Finger as ZKFinger
    PYZK_AVAILABLE = True
except ImportError:
    ZK = None
    ZKUser = None
    ZKFinger = None
    PYZK_AVAILABLE = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, 'data')
DB_PATH = os.path.join(DATA_DIR, 'attendance_local.db')

DEFAULT_DEVICES = [
    {'alias': 'MAIN1', 'sn': 'TDBD254200096', 'ip_address': '192.168.12.223', 'area_name': 'MAIN1', 'comm_key': 0},
    {'alias': 'MAIN 2', 'sn': 'TDBD241101196', 'ip_address': '192.168.12.222', 'area_name': 'MAIN 2', 'comm_key': 0},
    {'alias': 'E & TELESALES', 'sn': 'TDBD242100172', 'ip_address': '192.168.12.224', 'area_name': 'E & TELESALES', 'comm_key': 0},
    {'alias': 'E & CEASED', 'sn': 'TDBD241100793', 'ip_address': '192.168.12.221', 'area_name': 'E & CEASED', 'comm_key': 0},
]

DEFAULT_AREAS = [
    ('2', 'MAIN1'),
    ('3', 'MAIN 2'),
    ('4', 'E & TELESALES'),
    ('5', 'E & CEASED'),
]

_db_init_lock = threading.Lock()
_sync_lock = threading.Lock()
_sync_status = {
    'running': False,
    'phase': 'idle',
    'message': 'Idle',
    'started_at': None,
    'finished_at': None,
    'last_error': None
}


def get_conn():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _safe_add_column(conn, table, col_def):
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_def}")
    except sqlite3.OperationalError:
        pass


def init_db():
    with _db_init_lock:
        conn = get_conn()
        try:
            conn.execute('PRAGMA journal_mode=WAL;')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS employees (
                    emp_code TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    department TEXT DEFAULT '-',
                    position TEXT DEFAULT '-',
                    status TEXT DEFAULT 'Active',
                    source TEXT DEFAULT 'upstream',
                    updated_at TEXT
                )
            ''')
            # Migrate employees table with rich original-portal fields
            for col_def in [
                "first_name TEXT DEFAULT ''",
                "last_name TEXT DEFAULT ''",
                "card_no TEXT DEFAULT ''",
                "mobile TEXT DEFAULT ''",
                "email TEXT DEFAULT ''",
                "hire_date TEXT DEFAULT ''",
                "dev_privilege INTEGER DEFAULT 0",
                "areas TEXT DEFAULT '[]'",
                "fp_info TEXT DEFAULT '-'",
                "face_info TEXT DEFAULT '-'"
            ]:
                _safe_add_column(conn, 'employees', col_def)

            conn.execute('''
                CREATE TABLE IF NOT EXISTS transactions (
                    emp_code TEXT NOT NULL,
                    punch_time TEXT NOT NULL,
                    punch_date TEXT NOT NULL,
                    terminal_sn TEXT DEFAULT '',
                    terminal_alias TEXT NOT NULL,
                    area_alias TEXT DEFAULT '',
                    source TEXT DEFAULT 'upstream',
                    PRIMARY KEY (emp_code, punch_time, terminal_alias)
                )
            ''')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(punch_date)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_tx_date_emp ON transactions(punch_date, emp_code)')

            conn.execute('''
                CREATE TABLE IF NOT EXISTS devices (
                    alias TEXT PRIMARY KEY,
                    sn TEXT NOT NULL,
                    ip_address TEXT NOT NULL,
                    area_name TEXT NOT NULL,
                    comm_key INTEGER DEFAULT 0,
                    enabled INTEGER DEFAULT 1,
                    last_sync_at TEXT,
                    last_status TEXT DEFAULT 'unknown',
                    last_error TEXT,
                    user_count INTEGER DEFAULT 0,
                    record_count INTEGER DEFAULT 0,
                    comm_mode TEXT DEFAULT '',
                    status_note TEXT DEFAULT ''
                )
            ''')
            for col_def in [
                "comm_mode TEXT DEFAULT ''",
                "status_note TEXT DEFAULT ''"
            ]:
                _safe_add_column(conn, 'devices', col_def)

            conn.execute('''
                CREATE TABLE IF NOT EXISTS areas (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    area_code TEXT DEFAULT '',
                    area_name TEXT UNIQUE NOT NULL
                )
            ''')

            conn.execute('''
                CREATE TABLE IF NOT EXISTS departments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dept_code TEXT DEFAULT '',
                    dept_name TEXT UNIQUE NOT NULL
                )
            ''')

            conn.execute('''
                CREATE TABLE IF NOT EXISTS onboarding_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    emp_code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    department TEXT DEFAULT '-',
                    privilege INTEGER DEFAULT 0,
                    card TEXT DEFAULT '',
                    target_machines TEXT NOT NULL,
                    device_push_results TEXT,
                    upstream_sync_status TEXT DEFAULT 'local_only',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            ''')

            conn.execute('''
                CREATE TABLE IF NOT EXISTS adms_commands (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    terminal_sn TEXT NOT NULL,
                    command TEXT NOT NULL,
                    status TEXT DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    sent_at TEXT,
                    ack_at TEXT
                )
            ''')

            conn.execute('''
                CREATE TABLE IF NOT EXISTS sync_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            ''')

            conn.execute('''
                CREATE TABLE IF NOT EXISTS licenses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    license_key TEXT NOT NULL,
                    key_hash TEXT UNIQUE NOT NULL,
                    client_name TEXT NOT NULL DEFAULT 'Client Server',
                    notes TEXT DEFAULT '',
                    bound_machine_id TEXT DEFAULT '',
                    bound_machine_hash TEXT DEFAULT '',
                    duration_days INTEGER NOT NULL DEFAULT 30,
                    issued_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    revoked_at TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            ''')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_licenses_hash ON licenses(key_hash)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_licenses_status ON licenses(status)')

            for dev in DEFAULT_DEVICES:
                conn.execute('''
                    INSERT OR IGNORE INTO devices (alias, sn, ip_address, area_name, comm_key, enabled)
                    VALUES (?, ?, ?, ?, ?, 1)
                ''', (dev['alias'], dev['sn'], dev['ip_address'], dev['area_name'], dev['comm_key']))

            for code, name in DEFAULT_AREAS:
                conn.execute('INSERT OR IGNORE INTO areas (area_code, area_name) VALUES (?, ?)', (code, name))

            conn.execute("INSERT OR IGNORE INTO departments (dept_code, dept_name) VALUES ('1', 'Department')")
            conn.commit()
        finally:
            conn.close()


def set_meta(key, value):
    init_db()
    conn = get_conn()
    try:
        conn.execute('INSERT OR REPLACE INTO sync_meta (key, value) VALUES (?, ?)', (key, str(value)))
        conn.commit()
    finally:
        conn.close()


def get_meta(key, default=None):
    init_db()
    conn = get_conn()
    try:
        row = conn.execute('SELECT value FROM sync_meta WHERE key = ?', (key,)).fetchone()
        return row['value'] if row else default
    finally:
        conn.close()


def get_local_stats():
    init_db()
    conn = get_conn()
    try:
        emp_count = conn.execute('SELECT COUNT(*) FROM employees').fetchone()[0]
        active_emp_count = conn.execute("SELECT COUNT(*) FROM employees WHERE status = 'Active'").fetchone()[0]
        tx_count = conn.execute('SELECT COUNT(*) FROM transactions').fetchone()[0]
        latest_tx = conn.execute('SELECT MAX(punch_time) FROM transactions').fetchone()[0]
        latest_main1_tx = conn.execute("SELECT MAX(punch_time) FROM transactions WHERE terminal_alias = 'MAIN1'").fetchone()[0]
        earliest_tx = conn.execute('SELECT MIN(punch_date) FROM transactions').fetchone()[0]
        onboard_count = conn.execute('SELECT COUNT(*) FROM onboarding_queue').fetchone()[0]
        pending_up_count = conn.execute("SELECT COUNT(*) FROM onboarding_queue WHERE upstream_sync_status = 'pending_upstream'").fetchone()[0]
        devices_ok = conn.execute("SELECT COUNT(*) FROM devices WHERE last_status = 'online'").fetchone()[0]
        devices_total = conn.execute('SELECT COUNT(*) FROM devices WHERE enabled = 1').fetchone()[0]

        meta_rows = conn.execute('SELECT key, value FROM sync_meta').fetchall()
        meta = {r['key']: r['value'] for r in meta_rows}

        return {
            'employees_count': emp_count,
            'active_employees_count': active_emp_count,
            'transactions_count': tx_count,
            'latest_punch_time': latest_tx,
            'latest_main1_punch': latest_main1_tx,
            'earliest_punch_date': earliest_tx,
            'onboarding_count': onboard_count,
            'pending_upstream_onboarding': pending_up_count,
            'devices_online': devices_ok,
            'devices_total': devices_total,
            'last_upstream_emp_sync': meta.get('last_upstream_emp_sync'),
            'last_upstream_tx_sync': meta.get('last_upstream_tx_sync'),
            'last_device_sync': meta.get('last_device_sync'),
            'sync_running': _sync_status['running'],
            'sync_message': _sync_status['message']
        }
    finally:
        conn.close()


# ==============================================================================
# Areas & Departments CRUD
# ==============================================================================
def get_areas():
    init_db()
    conn = get_conn()
    try:
        rows = conn.execute('SELECT id, area_code, area_name FROM areas ORDER BY id ASC').fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def upsert_area(area_name, area_code=''):
    init_db()
    area_name = str(area_name or '').strip()
    if not area_name:
        raise ValueError("Area name is required.")
    conn = get_conn()
    try:
        conn.execute(
            'INSERT OR IGNORE INTO areas (area_code, area_name) VALUES (?, ?)',
            (str(area_code or '').strip(), area_name)
        )
        conn.commit()
    finally:
        conn.close()


def get_departments():
    init_db()
    conn = get_conn()
    try:
        rows = conn.execute('SELECT id, dept_code, dept_name FROM departments ORDER BY dept_name ASC').fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def upsert_department(dept_name, dept_code=''):
    init_db()
    dept_name = str(dept_name or '').strip()
    if not dept_name or dept_name == '-':
        return
    conn = get_conn()
    try:
        conn.execute(
            'INSERT OR IGNORE INTO departments (dept_code, dept_name) VALUES (?, ?)',
            (str(dept_code or '').strip(), dept_name)
        )
        conn.commit()
    finally:
        conn.close()


# ==============================================================================
# Employee & Transaction Local Storage Helpers
# ==============================================================================
def _parse_areas_field(raw):
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            return [x.strip() for x in raw.split(',') if x.strip()]
    return []


def upsert_employees(employees_dict, source='upstream', preserve_existing_dept=False, merge_areas=False):
    if not employees_dict:
        return 0
    init_db()
    now_iso = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn = get_conn()
    count = 0
    try:
        for code, emp in employees_dict.items():
            code_str = str(code).strip()
            if not code_str:
                continue
            name = (emp.get('name') or f'Employee {code_str}').strip()
            first_name = (emp.get('first_name') or '').strip()
            last_name = (emp.get('last_name') or '').strip()
            if not first_name and name and not name.startswith('Employee '):
                parts = name.split(' ', 1)
                first_name = parts[0]
                last_name = parts[1] if len(parts) > 1 else ''

            dept = (emp.get('department') or '-').strip() or '-'
            pos = (emp.get('position') or '-').strip() or '-'
            status = (emp.get('status') or 'Active').strip() or 'Active'
            card_no = str(emp.get('card_no') or emp.get('card') or '').strip()
            mobile = str(emp.get('mobile') or '').strip()
            email = str(emp.get('email') or '').strip()
            hire_date = str(emp.get('hire_date') or '').strip()
            dev_privilege = int(emp.get('dev_privilege') or emp.get('privilege') or 0)
            fp_info = str(emp.get('fp_info') or '-').strip() or '-'
            face_info = str(emp.get('face_info') or '-').strip() or '-'
            new_areas = _parse_areas_field(emp.get('areas'))

            existing = conn.execute('SELECT * FROM employees WHERE emp_code = ?', (code_str,)).fetchone()
            if existing:
                if preserve_existing_dept:
                    if (not dept or dept == '-') and existing['department']:
                        dept = existing['department']
                    if (not pos or pos == '-') and existing['position']:
                        pos = existing['position']
                    if (not name or name.startswith('Employee ')) and existing['name']:
                        name = existing['name']
                    if existing['status'] and source == 'device':
                        status = existing['status']
                if not card_no and existing['card_no']:
                    card_no = existing['card_no']
                if not mobile and existing['mobile']:
                    mobile = existing['mobile']
                if not email and existing['email']:
                    email = existing['email']
                if not hire_date and existing['hire_date']:
                    hire_date = existing['hire_date']
                if fp_info == '-' and existing['fp_info']:
                    fp_info = existing['fp_info']
                if face_info == '-' and existing['face_info']:
                    face_info = existing['face_info']

                existing_areas = _parse_areas_field(existing['areas'])
                if merge_areas:
                    merged = list(existing_areas)
                    for a in new_areas:
                        if a not in merged:
                            merged.append(a)
                    final_areas = merged
                elif new_areas:
                    final_areas = new_areas
                else:
                    final_areas = existing_areas

                # Don't let upstream overwrite a locally edited/onboarded record's door list if upstream isn't newer
                final_source = existing['source'] if (existing['source'] == 'local_manual' and source == 'device') else source
            else:
                final_areas = new_areas
                final_source = source

            if dept and dept != '-':
                conn.execute('INSERT OR IGNORE INTO departments (dept_code, dept_name) VALUES (?, ?)', ('', dept))

            conn.execute('''
                INSERT INTO employees (
                    emp_code, name, first_name, last_name, department, position,
                    card_no, mobile, email, hire_date, dev_privilege, areas,
                    fp_info, face_info, status, source, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(emp_code) DO UPDATE SET
                    name = excluded.name,
                    first_name = excluded.first_name,
                    last_name = excluded.last_name,
                    department = excluded.department,
                    position = excluded.position,
                    card_no = excluded.card_no,
                    mobile = excluded.mobile,
                    email = excluded.email,
                    hire_date = excluded.hire_date,
                    dev_privilege = excluded.dev_privilege,
                    areas = excluded.areas,
                    fp_info = excluded.fp_info,
                    face_info = excluded.face_info,
                    status = excluded.status,
                    source = excluded.source,
                    updated_at = excluded.updated_at
            ''', (
                code_str, name, first_name, last_name, dept, pos,
                card_no, mobile, email, hire_date, dev_privilege, json.dumps(final_areas),
                fp_info, face_info, status, final_source, now_iso
            ))
            count += 1
        conn.commit()
        return count
    finally:
        conn.close()


def get_local_employees():
    init_db()
    conn = get_conn()
    try:
        rows = conn.execute('SELECT * FROM employees').fetchall()
        result = {}
        for r in rows:
            result[r['emp_code']] = {
                'emp_code': r['emp_code'],
                'name': r['name'],
                'first_name': r['first_name'] or '',
                'last_name': r['last_name'] or '',
                'department': r['department'] or '-',
                'position': r['position'] or '-',
                'card_no': r['card_no'] or '',
                'mobile': r['mobile'] or '',
                'email': r['email'] or '',
                'hire_date': r['hire_date'] or '',
                'dev_privilege': int(r['dev_privilege'] or 0),
                'areas': _parse_areas_field(r['areas']),
                'fp_info': r['fp_info'] or '-',
                'face_info': r['face_info'] or '-',
                'status': r['status'] or 'Active',
                'source': r['source'] or 'local',
                'updated_at': r['updated_at'] or ''
            }
        return result
    finally:
        conn.close()


def upsert_transactions(tx_list, source='upstream'):
    if not tx_list:
        return 0
    init_db()
    conn = get_conn()
    inserted = 0
    try:
        rows_to_insert = []
        for t in tx_list:
            code = str(t.get('emp_code') or '').strip()
            punch_dt = str(t.get('punch_time') or '').strip()
            if not code or not punch_dt or ' ' not in punch_dt:
                continue
            punch_date = punch_dt.split(' ', 1)[0]
            sn = str(t.get('terminal_sn') or '').strip()
            alias = str(t.get('terminal_alias') or sn or 'Unknown').strip()
            area = str(t.get('area_alias') or alias).strip()
            rows_to_insert.append((code, punch_dt, punch_date, sn, alias, area, source))

        if rows_to_insert:
            before = conn.total_changes
            conn.executemany('''
                INSERT OR IGNORE INTO transactions
                (emp_code, punch_time, punch_date, terminal_sn, terminal_alias, area_alias, source)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', rows_to_insert)
            inserted = conn.total_changes - before
            conn.commit()
        return inserted
    finally:
        conn.close()


def query_local_transactions(start_date_str, end_date_str, emp_code=None):
    init_db()
    conn = get_conn()
    try:
        sql = '''
            SELECT emp_code, punch_time, terminal_sn, terminal_alias, area_alias
            FROM transactions
            WHERE punch_date >= ? AND punch_date <= ?
        '''
        params = [start_date_str, end_date_str]
        if emp_code:
            sql += ' AND emp_code = ?'
            params.append(str(emp_code).strip())
        sql += ' ORDER BY punch_time ASC'
        rows = conn.execute(sql, params).fetchall()
        return [
            {
                'emp_code': r['emp_code'],
                'punch_time': r['punch_time'],
                'terminal_sn': r['terminal_sn'],
                'terminal_alias': r['terminal_alias'],
                'area_alias': r['area_alias']
            }
            for r in rows
        ]
    finally:
        conn.close()


# ==============================================================================
# Device Management & Direct ZKTeco (Port 4370) Sync / Multi-Door Access
# ==============================================================================
def get_devices():
    init_db()
    conn = get_conn()
    try:
        rows = conn.execute('SELECT * FROM devices ORDER BY alias ASC').fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def add_device(alias, sn, ip_address, area_name='', comm_key=0):
    init_db()
    alias = str(alias or '').strip()
    sn = str(sn or '').strip() or alias
    ip_address = str(ip_address or '').strip()
    area_name = str(area_name or alias).strip()
    if not alias or not ip_address:
        raise ValueError("Device alias and IP address are required.")
    conn = get_conn()
    try:
        conn.execute('''
            INSERT OR REPLACE INTO devices (alias, sn, ip_address, area_name, comm_key, enabled)
            VALUES (?, ?, ?, ?, ?, 1)
        ''', (alias, sn, ip_address, area_name, int(comm_key or 0)))
        conn.execute('INSERT OR IGNORE INTO areas (area_code, area_name) VALUES (?, ?)', ('', area_name))
        conn.commit()
    finally:
        conn.close()


def update_device_config(alias, comm_key=None, ip_address=None, enabled=None, area_name=None):
    init_db()
    conn = get_conn()
    try:
        row = conn.execute('SELECT * FROM devices WHERE alias = ?', (alias,)).fetchone()
        if not row:
            raise ValueError(f"Unknown device '{alias}'")

        new_comm_key = int(comm_key) if comm_key is not None and str(comm_key).strip() != '' else row['comm_key']
        new_ip = str(ip_address).strip() if ip_address else row['ip_address']
        new_enabled = int(bool(enabled)) if enabled is not None else row['enabled']
        new_area = str(area_name).strip() if area_name else row['area_name']

        conn.execute(
            'UPDATE devices SET comm_key = ?, ip_address = ?, enabled = ?, area_name = ? WHERE alias = ?',
            (new_comm_key, new_ip, new_enabled, new_area, alias)
        )
        conn.commit()
    finally:
        conn.close()


def _connect_zk(ip_address, comm_key=0, timeout=5):
    if not PYZK_AVAILABLE:
        raise RuntimeError("pyzk library is not installed on server.")
    zk = ZK(ip_address, port=4370, timeout=timeout, password=int(comm_key or 0), force_udp=False, ommit_ping=True)
    return zk.connect()


def _is_adms_mode_error(exc):
    low = str(exc).lower()
    return "can't connect" in low or "invalid response" in low


def _friendly_zk_error(exc, dev):
    msg = str(exc)
    low = msg.lower()
    if _is_adms_mode_error(exc):
        return (
            f"{dev['alias']} ({dev['ip_address']}) uses ADMS Push mode "
            "(port 4370 direct TCP is disabled on this firmware)."
        )
    if 'unauth' in low or 'password' in low:
        return f"Wrong Comm Key for {dev['alias']} ({dev['ip_address']})."
    if 'timed out' in low:
        return f"Connection to {dev['alias']} ({dev['ip_address']}:4370) timed out."
    return msg


def _find_upstream_terminal(dev, terminals):
    sn = (dev.get('sn') or '').strip().upper()
    alias = (dev.get('alias') or '').strip().upper()
    ip = (dev.get('ip_address') or '').strip()
    for t in (terminals or []):
        t_sn = (t.get('sn') or '').strip().upper()
        t_alias = (t.get('alias') or '').strip().upper()
        t_ip = (t.get('ip_address') or '').strip()
        if (sn and t_sn == sn) or (alias and t_alias == alias) or (ip and t_ip == ip):
            return t
    return None


def sync_terminals_from_upstream(client):
    """Syncs live terminal status, user counts, and punch counts from Original easyWDMS portal."""
    if client is None:
        return []
    init_db()
    terminals = client.get_terminals() or []
    if not terminals:
        return []

    now_iso = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn = get_conn()
    updated = []
    try:
        existing_rows = [dict(r) for r in conn.execute('SELECT * FROM devices').fetchall()]
        for t in terminals:
            t_sn = (t.get('sn') or '').strip()
            t_alias = (t.get('alias') or t.get('area_name') or t_sn).strip()
            t_ip = (t.get('ip_address') or '').strip()
            t_area = (t.get('area_name') or (t.get('area') or {}).get('area_name') or t_alias).strip()
            t_state = int(t.get('state') if t.get('state') is not None else 1)
            t_users = int(t.get('user_count') or 0)
            t_records = int(t.get('transaction_count') or 0)
            t_last_act = (t.get('last_activity') or '').strip() or now_iso

            if not t_alias:
                continue

            matched = _find_upstream_terminal({'sn': t_sn, 'alias': t_alias, 'ip_address': t_ip}, existing_rows)
            if not matched:
                status_val = 'online' if t_state == 1 else 'error'
                err_val = None if t_state == 1 else f"{t_alias} is offline on Original Server."
                conn.execute('''
                    INSERT INTO devices (
                        alias, sn, ip_address, area_name, comm_key, enabled,
                        last_sync_at, last_status, last_error, user_count, record_count,
                        comm_mode, status_note
                    )
                    VALUES (?, ?, ?, ?, 0, 1, ?, ?, ?, ?, ?, 'adms_upstream', ?)
                ''', (
                    t_alias, t_sn or t_alias, t_ip, t_area,
                    t_last_act, status_val, err_val, t_users, t_records,
                    'Connected via Original Server (ADMS Push)' if t_state == 1 else ''
                ))
                updated.append(t_alias)
                continue

            db_alias = matched['alias']
            cur_mode = (matched.get('comm_mode') or '').strip()
            cur_status = (matched.get('last_status') or '').strip()
            final_users = t_users if t_users > 0 else int(matched.get('user_count') or 0)
            final_records = max(t_records, int(matched.get('record_count') or 0)) if t_records > 0 else int(matched.get('record_count') or 0)

            if t_state == 1:
                if cur_mode == 'direct_tcp' and cur_status == 'online':
                    conn.execute('''
                        UPDATE devices
                        SET sn = COALESCE(NULLIF(?, ''), sn),
                            ip_address = COALESCE(NULLIF(?, ''), ip_address),
                            area_name = COALESCE(NULLIF(?, ''), area_name),
                            user_count = ?, record_count = ?
                        WHERE alias = ?
                    ''', (t_sn, t_ip, t_area, final_users, final_records, db_alias))
                else:
                    conn.execute('''
                        UPDATE devices
                        SET sn = COALESCE(NULLIF(?, ''), sn),
                            ip_address = COALESCE(NULLIF(?, ''), ip_address),
                            area_name = COALESCE(NULLIF(?, ''), area_name),
                            last_status = 'online',
                            last_error = NULL,
                            last_sync_at = ?,
                            user_count = ?,
                            record_count = ?,
                            comm_mode = 'adms_upstream',
                            status_note = 'Connected via Original Server (ADMS Push)'
                        WHERE alias = ?
                    ''', (t_sn, t_ip, t_area, t_last_act, final_users, final_records, db_alias))
            else:
                if cur_mode not in ('direct_tcp', 'adms_local') or cur_status != 'online':
                    conn.execute('''
                        UPDATE devices
                        SET last_status = 'error',
                            last_error = ?,
                            user_count = ?,
                            record_count = ?,
                            comm_mode = 'adms_upstream',
                            status_note = ''
                        WHERE alias = ?
                    ''', (f"{db_alias} is offline on Original Server (last activity: {t_last_act}).", final_users, final_records, db_alias))
            updated.append(db_alias)

        conn.commit()
        return updated
    finally:
        conn.close()


def _resolve_adms_online_from_upstream(dev, upstream_client):
    """Checks if a device that blocks port 4370 TCP is online via Original Server ADMS Push."""
    if upstream_client is None:
        return None
    try:
        terminals = upstream_client.get_terminals() or []
        t = _find_upstream_terminal(dev, terminals)
        if t and int(t.get('state') if t.get('state') is not None else 0) == 1:
            return t
    except Exception:
        pass
    return None


def test_device_connection(alias, upstream_client=None):
    init_db()
    devices = {d['alias']: d for d in get_devices()}
    dev = devices.get(alias)
    if not dev:
        raise ValueError(f"Unknown device '{alias}'")

    now_iso = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn_db = get_conn()
    try:
        zk_conn = _connect_zk(dev['ip_address'], dev['comm_key'], timeout=5)
        try:
            fw = zk_conn.get_firmware_version()
            sn = zk_conn.get_serialnumber() or dev['sn']
            users = zk_conn.get_users()
            user_count = len(users)
        finally:
            try:
                zk_conn.disconnect()
            except Exception:
                pass

        conn_db.execute('''
            UPDATE devices
            SET last_status = 'online', last_error = NULL, last_sync_at = ?, user_count = ?, sn = ?,
                comm_mode = 'direct_tcp', status_note = 'Direct TCP (Port 4370) OK'
            WHERE alias = ?
        ''', (now_iso, user_count, sn, alias))
        conn_db.commit()
        return {
            'success': True,
            'alias': alias,
            'ip_address': dev['ip_address'],
            'sn': sn,
            'firmware': fw,
            'user_count': user_count,
            'status': 'online',
            'comm_mode': 'direct_tcp',
            'message': f"{alias} connected via Direct TCP! Users: {user_count}"
        }
    except Exception as e:
        if _is_adms_mode_error(e):
            t = _resolve_adms_online_from_upstream(dev, upstream_client)
            if t:
                sn = (t.get('sn') or dev['sn']).strip()
                user_count = int(t.get('user_count') or dev.get('user_count') or 0)
                rec_count = int(t.get('transaction_count') or dev.get('record_count') or 0)
                last_act = (t.get('last_activity') or '').strip() or now_iso
                conn_db.execute('''
                    UPDATE devices
                    SET last_status = 'online', last_error = NULL, last_sync_at = ?,
                        user_count = ?, record_count = ?, sn = ?,
                        comm_mode = 'adms_upstream', status_note = 'Connected via Original Server (ADMS Push)'
                    WHERE alias = ?
                ''', (last_act, user_count, rec_count, sn, alias))
                conn_db.commit()
                return {
                    'success': True,
                    'alias': alias,
                    'ip_address': dev['ip_address'],
                    'sn': sn,
                    'firmware': t.get('fw_ver') or 'ADMS Push',
                    'user_count': user_count,
                    'record_count': rec_count,
                    'status': 'online',
                    'comm_mode': 'adms_upstream',
                    'message': f"{alias} is online via Original Server (ADMS Push; Users: {user_count})."
                }

        err_msg = _friendly_zk_error(e, dev)
        conn_db.execute('''
            UPDATE devices SET last_status = 'error', last_error = ?, status_note = '' WHERE alias = ?
        ''', (err_msg, alias))
        conn_db.commit()
        return {
            'success': False,
            'alias': alias,
            'ip_address': dev['ip_address'],
            'error': err_msg,
            'status': 'error'
        }
    finally:
        conn_db.close()


def sync_device_time(alias):
    devices = {d['alias']: d for d in get_devices()}
    dev = devices.get(alias)
    if not dev:
        raise ValueError(f"Unknown device '{alias}'")
    try:
        zk_conn = _connect_zk(dev['ip_address'], dev['comm_key'], timeout=6)
    except Exception as e:
        return {'success': False, 'alias': alias, 'error': _friendly_zk_error(e, dev)}
    try:
        now_dt = datetime.now()
        zk_conn.set_time(now_dt)
        return {'success': True, 'alias': alias, 'time_set': now_dt.strftime('%Y-%m-%d %H:%M:%S')}
    finally:
        try:
            zk_conn.disconnect()
        except Exception:
            pass


def restart_device(alias):
    devices = {d['alias']: d for d in get_devices()}
    dev = devices.get(alias)
    if not dev:
        raise ValueError(f"Unknown device '{alias}'")
    try:
        zk_conn = _connect_zk(dev['ip_address'], dev['comm_key'], timeout=6)
    except Exception as e:
        return {'success': False, 'alias': alias, 'error': _friendly_zk_error(e, dev)}
    try:
        zk_conn.restart()
        return {'success': True, 'alias': alias, 'message': f'{alias} reboot command sent.'}
    finally:
        try:
            zk_conn.disconnect()
        except Exception:
            pass


def sync_from_local_devices(include_attendance=True, target_aliases=None, upstream_client=None):
    """Pulls users (and optionally attendance logs) directly from enabled biometric machines."""
    init_db()
    results = []
    devices = get_devices()
    now_iso = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    for dev in devices:
        if not dev['enabled']:
            continue
        if target_aliases and dev['alias'] not in target_aliases:
            continue

        alias = dev['alias']
        area_name = dev['area_name'] or alias
        conn_db = get_conn()
        try:
            timeout = 45 if include_attendance else 6
            zk_conn = _connect_zk(dev['ip_address'], dev['comm_key'], timeout=timeout)
            try:
                sn = zk_conn.get_serialnumber() or dev['sn']
                users = zk_conn.get_users()
                emp_map = {}
                for u in users:
                    uid_code = str(u.user_id or '').strip()
                    if not uid_code:
                        continue
                    emp_map[uid_code] = {
                        'emp_code': uid_code,
                        'name': (u.name or '').strip() or f'Employee {uid_code}',
                        'department': '-',
                        'position': '-',
                        'card_no': str(u.card) if getattr(u, 'card', 0) else '',
                        'dev_privilege': int(getattr(u, 'privilege', 0) or 0),
                        'areas': [area_name],
                        'status': 'Active'
                    }
                upsert_employees(emp_map, source='device', preserve_existing_dept=True, merge_areas=True)

                att_count = 0
                if include_attendance:
                    att_logs = zk_conn.get_attendance()
                    tx_rows = []
                    for a in att_logs:
                        uid_code = str(a.user_id or '').strip()
                        ts = a.timestamp
                        if not uid_code or not ts:
                            continue
                        punch_dt = ts.strftime('%Y-%m-%d %H:%M:%S') if hasattr(ts, 'strftime') else str(ts)
                        tx_rows.append({
                            'emp_code': uid_code,
                            'punch_time': punch_dt,
                            'terminal_sn': sn,
                            'terminal_alias': alias,
                            'area_alias': area_name
                        })
                    upsert_transactions(tx_rows, source='device')
                    att_count = len(tx_rows)
            finally:
                try:
                    zk_conn.disconnect()
                except Exception:
                    pass

            conn_db.execute('''
                UPDATE devices
                SET last_status = 'online', last_error = NULL, last_sync_at = ?,
                    user_count = ?, record_count = CASE WHEN ? > 0 THEN ? ELSE record_count END, sn = ?,
                    comm_mode = 'direct_tcp', status_note = 'Direct TCP (Port 4370) OK'
                WHERE alias = ?
            ''', (now_iso, len(users), att_count, att_count, sn, alias))
            conn_db.commit()
            results.append({
                'alias': alias,
                'success': True,
                'users': len(users),
                'attendance_pulled': att_count
            })
        except Exception as e:
            if _is_adms_mode_error(e):
                t = _resolve_adms_online_from_upstream(dev, upstream_client)
                if t:
                    sn = (t.get('sn') or dev['sn']).strip()
                    user_count = int(t.get('user_count') or dev.get('user_count') or 0)
                    rec_count = int(t.get('transaction_count') or dev.get('record_count') or 0)
                    last_act = (t.get('last_activity') or '').strip() or now_iso
                    conn_db.execute('''
                        UPDATE devices
                        SET last_status = 'online', last_error = NULL, last_sync_at = ?,
                            user_count = ?, record_count = ?, sn = ?,
                            comm_mode = 'adms_upstream', status_note = 'Connected via Original Server (ADMS Push)'
                        WHERE alias = ?
                    ''', (last_act, user_count, rec_count, sn, alias))
                    conn_db.commit()
                    results.append({
                        'alias': alias,
                        'success': True,
                        'mode': 'adms_upstream',
                        'users': user_count,
                        'attendance_pulled': 0,
                        'message': 'Online via Original Server (ADMS Push)'
                    })
                    continue

            err_msg = _friendly_zk_error(e, dev)
            conn_db.execute('''
                UPDATE devices SET last_status = 'error', last_error = ?, status_note = '' WHERE alias = ?
            ''', (err_msg, alias))
            conn_db.commit()
            results.append({
                'alias': alias,
                'success': False,
                'error': err_msg
            })
        finally:
            conn_db.close()

    set_meta('last_device_sync', now_iso)
    return results


def sync_from_upstream(client, days_back=31, start_date_override=None, sync_metadata=True):
    """
    Resilient sync of employees, areas, departments, and 1-day chunked transactions
    from original easyWDMS portal into local SQLite DB.
    """
    init_db()
    now_iso = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    emp_count = 0

    # Keep local device table aligned with live terminal status on original portal
    try:
        sync_terminals_from_upstream(client)
    except Exception:
        pass

    if sync_metadata:
        try:
            for a in client.get_areas():
                an = (a.get('area_name') or '').strip()
                if an and an.lower() != 'not authorized':
                    upsert_area(an, a.get('area_code') or '')
        except Exception:
            pass

        try:
            for d in client.get_departments():
                dn = (d.get('dept_name') or '').strip()
                if dn:
                    upsert_department(dn, d.get('dept_code') or '')
        except Exception:
            pass

        emps = client.get_employees()

        # Reconcile any locally onboarded active employees missing from upstream list
        try:
            local_emps = get_local_employees()
            conn_chk = get_conn()
            try:
                onboarded_codes = set(
                    r[0] for r in conn_chk.execute("SELECT DISTINCT emp_code FROM onboarding_queue").fetchall()
                )
            finally:
                conn_chk.close()

            repaired_any = False
            for lcode, lemp in local_emps.items():
                if (
                    lemp.get('status') == 'Active'
                    and lemp.get('source') == 'local_manual'
                    and lcode in onboarded_codes
                    and lcode not in emps
                ):
                    try:
                        res = client.upsert_employee_upstream(lemp)
                        if res.get('success'):
                            repaired_any = True
                    except Exception as rec_err:
                        print(f"Reconcile upstream onboarding warning for {lcode}: {rec_err}")
            if repaired_any:
                emps = client.get_employees()
        except Exception as rec_outer_err:
            print(f"Upstream onboarding reconciliation warning: {rec_outer_err}")

        emp_count = upsert_employees(emps, source='upstream', preserve_existing_dept=False, merge_areas=False)
        set_meta('last_upstream_emp_sync', now_iso)

    end_dt = date.today()
    if start_date_override:
        start_dt = datetime.strptime(start_date_override, '%Y-%m-%d').date() if isinstance(start_date_override, str) else start_date_override
    else:
        start_dt = end_dt - timedelta(days=max(1, int(days_back) - 1))

    # Fetch in 1-day chunks (newest -> oldest or oldest -> newest) so slow upstream doesn't timeout
    total_tx = 0
    chunk_day = end_dt
    while chunk_day >= start_dt:
        d_str = chunk_day.strftime('%Y-%m-%d')
        for attempt in range(2):
            try:
                txs = client.fetch_transactions(d_str, d_str)
                if txs:
                    upsert_transactions(txs, source='upstream')
                    total_tx += len(txs)
                break
            except Exception as chunk_err:
                if attempt == 1:
                    print(f"Upstream day {d_str} skipped: {chunk_err}")
                else:
                    time.sleep(1)
        chunk_day -= timedelta(days=1)

    set_meta('last_upstream_tx_sync', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))

    return {
        'employees_synced': emp_count,
        'transactions_fetched': total_tx,
        'period': f"{start_dt.strftime('%Y-%m-%d')} to {end_dt.strftime('%Y-%m-%d')}",
        'synced_at': now_iso
    }


def process_pending_upstream_onboarding(client):
    """Auto-pushes offline-onboarded employees to Original Portal once it recovers."""
    init_db()
    conn = get_conn()
    synced = 0
    try:
        rows = conn.execute(
            "SELECT * FROM onboarding_queue WHERE upstream_sync_status = 'pending_upstream' ORDER BY id ASC"
        ).fetchall()
        emps = get_local_employees()
        for r in rows:
            emp = emps.get(r['emp_code'])
            if not emp:
                continue
            try:
                res = client.upsert_employee_upstream(emp)
                if res.get('success'):
                    now_iso = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    conn.execute(
                        "UPDATE onboarding_queue SET upstream_sync_status = 'synced_upstream', updated_at = ? WHERE id = ?",
                        (now_iso, r['id'])
                    )
                    conn.commit()
                    synced += 1
                else:
                    print(f"Pending upstream onboarding failed for {r['emp_code']}: {res.get('error')}")
            except Exception as err:
                print(f"Pending upstream onboarding error for {r['emp_code']}: {err}")
                continue
        return synced
    finally:
        conn.close()


# ==============================================================================
# ADMS Command Queue (for devices in Cloud/Push mode)
# ==============================================================================
def queue_adms_command(terminal_sn, cmd_text):
    if not terminal_sn or not cmd_text:
        return
    init_db()
    conn = get_conn()
    try:
        conn.execute(
            'INSERT INTO adms_commands (terminal_sn, command, status, created_at) VALUES (?, ?, ?, ?)',
            (terminal_sn, cmd_text, 'pending', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        )
        conn.commit()
    finally:
        conn.close()


# ==============================================================================
# Multi-Door Access Control & Employee Onboarding / Edit / Delete
# ==============================================================================
def _collect_user_templates_from_devices(emp_code, devices_list):
    """Finds existing fingerprint templates for emp_code from any reachable machine."""
    if not PYZK_AVAILABLE:
        return []
    for dev in devices_list:
        if not dev['enabled']:
            continue
        try:
            zk_conn = _connect_zk(dev['ip_address'], dev['comm_key'], timeout=4)
            try:
                users = zk_conn.get_users()
                matched = next((u for u in users if str(u.user_id or '').strip() == emp_code), None)
                if matched:
                    all_temps = zk_conn.get_templates()
                    user_temps = [t for t in all_temps if int(t.uid) == int(matched.uid)]
                    if user_temps:
                        return user_temps
            finally:
                try:
                    zk_conn.disconnect()
                except Exception:
                    pass
        except Exception:
            continue
    return []


def _resolve_devices_for_areas(selected_areas, devices_list):
    """Maps selected area/machine names to enabled device records."""
    norm = set(str(a).strip().upper() for a in (selected_areas or []) if str(a).strip())
    granted = []
    revoked = []
    for dev in devices_list:
        if not dev['enabled']:
            continue
        alias_u = dev['alias'].strip().upper()
        area_u = (dev['area_name'] or '').strip().upper()
        if alias_u in norm or area_u in norm:
            granted.append(dev)
        else:
            revoked.append(dev)
    return granted, revoked


def save_employee_and_door_access(
    emp_code,
    name=None,
    first_name='',
    last_name='',
    department='-',
    position='-',
    card='',
    mobile='',
    email='',
    hire_date='',
    privilege=0,
    status='Active',
    target_machines=None,
    revoke_unchecked=False,
    sync_templates=True,
    record_history=True,
    upstream_client=None
):
    """
    Full original-style employee onboarding/editing + multi-door access control:
    1. Saves/updates employee with assigned Areas/Doors in local SQLite DB.
    2. Pushes employee to all selected biometric doors via pyzk (and copies FP templates if available).
    3. Optionally revokes (deletes) employee from unchecked doors when revoke_unchecked=True.
    4. Queues ADMS user update/delete commands for any push-only devices.
    """
    init_db()
    emp_code = str(emp_code or '').strip()
    first_name = str(first_name or '').strip()
    last_name = str(last_name or '').strip()
    name = str(name or '').strip()
    if not name and (first_name or last_name):
        name = f"{first_name} {last_name}".strip()
    if not first_name and name:
        parts = name.split(' ', 1)
        first_name = parts[0]
        if not last_name and len(parts) > 1:
            last_name = parts[1]

    department = str(department or '-').strip() or '-'
    position = str(position or '-').strip() or '-'
    card_str = str(card or '').strip()
    mobile = str(mobile or '').strip()
    email = str(email or '').strip()
    hire_date = str(hire_date or '').strip()
    privilege = int(privilege or 0)
    status = str(status or 'Active').strip() or 'Active'

    if not emp_code:
        raise ValueError("Employee Code is required.")
    if not name:
        raise ValueError("Employee Name is required.")

    if target_machines is None:
        target_machines = ['MAIN 2']
    target_machines = [str(m).strip() for m in target_machines if str(m).strip()]

    # 1. Save employee & assigned door areas in local DB
    upsert_employees({
        emp_code: {
            'emp_code': emp_code,
            'name': name,
            'first_name': first_name,
            'last_name': last_name,
            'department': department,
            'position': position,
            'card_no': card_str,
            'mobile': mobile,
            'email': email,
            'hire_date': hire_date,
            'dev_privilege': privilege,
            'areas': target_machines,
            'status': status
        }
    }, source='local_manual', preserve_existing_dept=False, merge_areas=False)

    devices_list = get_devices()
    granted_devs, revoked_devs = _resolve_devices_for_areas(target_machines, devices_list)
    push_results = {}

    # Optional: Sync to Original easyWDMS Portal API when online (handles ADMS-only machines like MAIN1 without Comm Key!)
    upstream_result = None
    if upstream_client is not None and status == 'Active':
        try:
            upstream_result = upstream_client.upsert_employee_upstream({
                'emp_code': emp_code,
                'name': name,
                'first_name': first_name,
                'last_name': last_name,
                'department': department,
                'position': position,
                'card_no': card_str,
                'mobile': mobile,
                'email': email,
                'hire_date': hire_date,
                'dev_privilege': privilege,
                'areas': target_machines
            })
        except Exception as ue:
            upstream_result = {'success': False, 'error': str(ue)}

    card_int = int(card_str) if card_str.isdigit() else 0
    zk_name = name[:24]

    source_templates = []
    if sync_templates and granted_devs and status == 'Active':
        source_templates = _collect_user_templates_from_devices(emp_code, devices_list)

    # 2. Push to granted doors (or revoke if status != Active)
    for dev in granted_devs:
        alias = dev['alias']
        if status != 'Active':
            # Inactive/Resigned -> remove from device
            try:
                zk_conn = _connect_zk(dev['ip_address'], dev['comm_key'], timeout=5)
                try:
                    zk_conn.delete_user(user_id=emp_code)
                    try:
                        zk_conn.refresh_data()
                    except Exception:
                        pass
                finally:
                    zk_conn.disconnect()
                push_results[alias] = {'success': True, 'action': 'removed_inactive', 'message': f'Removed from {alias} (Inactive)'}
            except Exception as e:
                if upstream_result and upstream_result.get('success'):
                    push_results[alias] = {
                        'success': True,
                        'action': 'removed_via_original',
                        'message': f"Removed via Original Portal ADMS"
                    }
                else:
                    push_results[alias] = {'success': False, 'error': _friendly_zk_error(e, dev)}
            continue

        try:
            zk_conn = _connect_zk(dev['ip_address'], dev['comm_key'], timeout=6)
            try:
                existing_users = zk_conn.get_users()
                matched_uid = None
                used_uids = set()
                for u in existing_users:
                    used_uids.add(int(u.uid))
                    if str(u.user_id or '').strip() == emp_code:
                        matched_uid = int(u.uid)

                if matched_uid is not None:
                    target_uid = matched_uid
                    action_label = 'updated'
                else:
                    target_uid = 1
                    if used_uids:
                        candidate = max(used_uids) + 1
                        if candidate <= 65535 and candidate not in used_uids:
                            target_uid = candidate
                        else:
                            for idx in range(1, 65535):
                                if idx not in used_uids:
                                    target_uid = idx
                                    break
                    action_label = 'added'

                zk_conn.set_user(
                    uid=target_uid,
                    name=zk_name,
                    privilege=privilege,
                    password='',
                    group_id='',
                    user_id=emp_code,
                    card=card_int
                )

                copied_fps = 0
                if source_templates and ZKUser and ZKFinger:
                    try:
                        zk_user_obj = ZKUser(target_uid, zk_name, privilege, '', '', emp_code, card_int)
                        remapped_fingers = [
                            ZKFinger(target_uid, t.fid, t.valid, t.template)
                            for t in source_templates
                        ]
                        zk_conn.save_user_template(zk_user_obj, remapped_fingers)
                        copied_fps = len(remapped_fingers)
                    except Exception:
                        copied_fps = 0

                try:
                    zk_conn.refresh_data()
                except Exception:
                    pass
            finally:
                try:
                    zk_conn.disconnect()
                except Exception:
                    pass

            fp_note = f", {copied_fps} FP template(s) synced" if copied_fps else ""
            push_results[alias] = {
                'success': True,
                'action': action_label,
                'uid': target_uid,
                'templates_synced': copied_fps,
                'message': f"Access granted ({action_label}, UID {target_uid}{fp_note})"
            }
        except Exception as e:
            if upstream_result and upstream_result.get('success'):
                push_results[alias] = {
                    'success': True,
                    'action': 'via_original_portal',
                    'message': f"Synced via Original Portal ADMS ({upstream_result.get('action', 'updated')}, no Comm Key needed)"
                }
            else:
                push_results[alias] = {
                    'success': False,
                    'error': _friendly_zk_error(e, dev)
                }
                # Queue ADMS command fallback if this device pushes via ADMS
                if dev.get('sn'):
                    queue_adms_command(
                        dev['sn'],
                        f"DATA UPDATE USERINFO PIN={emp_code}\tName={zk_name}\tPri={privilege}\tCard={card_int}"
                    )

    # 3. Revoke from unchecked doors if requested
    if revoke_unchecked:
        for dev in revoked_devs:
            alias = dev['alias']
            try:
                zk_conn = _connect_zk(dev['ip_address'], dev['comm_key'], timeout=5)
                try:
                    existing_users = zk_conn.get_users()
                    matched = next((u for u in existing_users if str(u.user_id or '').strip() == emp_code), None)
                    if matched:
                        zk_conn.delete_user(uid=int(matched.uid), user_id=emp_code)
                        try:
                            zk_conn.refresh_data()
                        except Exception:
                            pass
                        push_results[alias] = {
                            'success': True,
                            'action': 'revoked',
                            'message': f"Access revoked (removed from {alias})"
                        }
                finally:
                    try:
                        zk_conn.disconnect()
                    except Exception:
                        pass
            except Exception as e:
                if upstream_result and upstream_result.get('success'):
                    push_results[alias] = {
                        'success': True,
                        'action': 'revoked_via_original',
                        'message': f"Door removed via Original Portal ADMS"
                    }
                else:
                    push_results[alias] = {
                        'success': False,
                        'action': 'revoke_failed',
                        'error': _friendly_zk_error(e, dev)
                    }
                    if dev.get('sn'):
                        queue_adms_command(dev['sn'], f"DATA DELETE USERINFO PIN={emp_code}")

    now_iso = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    if upstream_result and upstream_result.get('success'):
        up_sync_status = 'synced_upstream'
    elif status == 'Active':
        up_sync_status = 'pending_upstream'
    else:
        up_sync_status = 'local_active'

    record_id = None
    if record_history:
        conn = get_conn()
        try:
            conn.execute('''
                INSERT INTO onboarding_queue
                (emp_code, name, department, privilege, card, target_machines, device_push_results, upstream_sync_status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                emp_code, name, department, privilege, card_str,
                json.dumps(target_machines), json.dumps(push_results),
                up_sync_status, now_iso, now_iso
            ))
            record_id = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
            conn.commit()
        finally:
            conn.close()

    return {
        'id': record_id,
        'emp_code': emp_code,
        'name': name,
        'department': department,
        'position': position,
        'areas': target_machines,
        'target_machines': target_machines,
        'device_push_results': push_results,
        'upstream_sync': {
            'status': up_sync_status,
            'success': bool(upstream_result and upstream_result.get('success')),
            'action': upstream_result.get('action') if isinstance(upstream_result, dict) else None,
            'error': upstream_result.get('error') if isinstance(upstream_result, dict) else None,
        },
        'created_at': now_iso
    }


# Keep backward-compatible alias
def onboard_employee(emp_code, name, department='-', card='', privilege=0, target_machines=None):
    return save_employee_and_door_access(
        emp_code=emp_code,
        name=name,
        department=department,
        card=card,
        privilege=privilege,
        target_machines=target_machines,
        revoke_unchecked=False,
        sync_templates=True,
        record_history=True
    )


def delete_employee_local(emp_code, remove_from_devices=True):
    init_db()
    emp_code = str(emp_code or '').strip()
    if not emp_code:
        raise ValueError("Employee Code is required.")

    device_results = {}
    if remove_from_devices:
        for dev in get_devices():
            if not dev['enabled']:
                continue
            try:
                zk_conn = _connect_zk(dev['ip_address'], dev['comm_key'], timeout=5)
                try:
                    existing_users = zk_conn.get_users()
                    matched = next((u for u in existing_users if str(u.user_id or '').strip() == emp_code), None)
                    if matched:
                        zk_conn.delete_user(uid=int(matched.uid), user_id=emp_code)
                        try:
                            zk_conn.refresh_data()
                        except Exception:
                            pass
                        device_results[dev['alias']] = {'success': True, 'message': 'Removed'}
                finally:
                    try:
                        zk_conn.disconnect()
                    except Exception:
                        pass
            except Exception as e:
                device_results[dev['alias']] = {'success': False, 'error': _friendly_zk_error(e, dev)}

    conn = get_conn()
    try:
        conn.execute('DELETE FROM employees WHERE emp_code = ?', (emp_code,))
        conn.commit()
    finally:
        conn.close()

    return {'emp_code': emp_code, 'device_results': device_results}


def push_area_employees_to_device(alias, upstream_client=None):
    """Pushes all Active employees assigned to this device's area onto the machine."""
    init_db()
    devices = {d['alias']: d for d in get_devices()}
    dev = devices.get(alias)
    if not dev:
        raise ValueError(f"Unknown device '{alias}'")

    area_u = (dev['area_name'] or alias).strip().upper()
    alias_u = alias.strip().upper()
    emps = get_local_employees()

    eligible = []
    for emp in emps.values():
        if emp.get('status') != 'Active':
            continue
        emp_areas = [a.strip().upper() for a in (emp.get('areas') or [])]
        if area_u in emp_areas or alias_u in emp_areas:
            eligible.append(emp)

    try:
        zk_conn = _connect_zk(dev['ip_address'], dev['comm_key'], timeout=10)
    except Exception as e:
        if _is_adms_mode_error(e) and upstream_client is not None:
            synced = 0
            for emp in eligible:
                try:
                    res = upstream_client.upsert_employee_upstream(emp)
                    if res.get('success'):
                        synced += 1
                except Exception:
                    pass
            return {
                'success': True,
                'alias': alias,
                'eligible_count': len(eligible),
                'pushed': synced,
                'mode': 'adms_upstream',
                'message': f"Synced {synced}/{len(eligible)} door users via Original Server ADMS Push."
            }
        raise RuntimeError(_friendly_zk_error(e, dev))
    pushed = 0
    try:
        existing_users = zk_conn.get_users()
        by_userid = {str(u.user_id or '').strip(): int(u.uid) for u in existing_users if str(u.user_id or '').strip()}
        used_uids = set(int(u.uid) for u in existing_users)
        next_uid = (max(used_uids) + 1) if used_uids else 1

        for emp in eligible:
            code = emp['emp_code']
            if code in by_userid:
                uid = by_userid[code]
            else:
                while next_uid in used_uids:
                    next_uid += 1
                uid = next_uid
                used_uids.add(uid)
                next_uid += 1
            card_int = int(emp['card_no']) if str(emp.get('card_no') or '').isdigit() else 0
            zk_conn.set_user(
                uid=uid,
                name=(emp['name'] or code)[:24],
                privilege=int(emp.get('dev_privilege') or 0),
                password='',
                group_id='',
                user_id=code,
                card=card_int
            )
            pushed += 1
        try:
            zk_conn.refresh_data()
        except Exception:
            pass
    finally:
        try:
            zk_conn.disconnect()
        except Exception:
            pass

    return {'alias': alias, 'eligible_count': len(eligible), 'pushed': pushed}


def get_onboarding_history(limit=30):
    init_db()
    conn = get_conn()
    try:
        rows = conn.execute(
            'SELECT * FROM onboarding_queue ORDER BY id DESC LIMIT ?',
            (int(limit),)
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            try:
                item['target_machines'] = json.loads(item['target_machines'] or '[]')
            except Exception:
                item['target_machines'] = []
            try:
                item['device_push_results'] = json.loads(item['device_push_results'] or '{}')
            except Exception:
                item['device_push_results'] = {}
            out.append(item)
        return out
    finally:
        conn.close()


# ==============================================================================
# ADMS / iClock HTTP Push Protocol Support
# ==============================================================================
def handle_adms_cdata(sn, table, raw_body):
    """Receives live ADMS HTTP pushes (/iclock/cdata) from ZKTeco devices pointed at local server."""
    init_db()
    sn = str(sn or '').strip()
    table = str(table or '').strip().upper()
    devices = {d['sn']: d for d in get_devices()}
    dev = devices.get(sn)
    alias = dev['alias'] if dev else (sn or 'ADMS')
    area_name = dev['area_name'] if dev else alias

    if table == 'ATTLOG':
        txs = []
        for line in (raw_body or '').splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split('\t')
            if len(parts) >= 2:
                pin = parts[0].strip()
                ts = parts[1].strip()
                if pin and ts:
                    txs.append({
                        'emp_code': pin,
                        'punch_time': ts,
                        'terminal_sn': sn,
                        'terminal_alias': alias,
                        'area_alias': area_name
                    })
        if txs:
            upsert_transactions(txs, source='adms')
            now_iso = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            conn = get_conn()
            try:
                conn.execute(
                    "UPDATE devices SET last_status = 'online', last_error = NULL, last_sync_at = ?, "
                    "comm_mode = 'adms_local', status_note = 'Connected via Local ADMS Push' WHERE sn = ?",
                    (now_iso, sn)
                )
                conn.commit()
            finally:
                conn.close()
        return f"OK: {len(txs)}"

    if table == 'OPERLOG':
        emp_map = {}
        for line in (raw_body or '').splitlines():
            line = line.strip()
            if line.startswith('USER '):
                kv = {}
                for token in line[5:].split('\t'):
                    if '=' in token:
                        k, v = token.split('=', 1)
                        kv[k.strip()] = v.strip()
                pin = kv.get('PIN', '')
                if pin:
                    emp_map[pin] = {
                        'emp_code': pin,
                        'name': kv.get('Name') or f'Employee {pin}',
                        'card_no': kv.get('Card', ''),
                        'dev_privilege': int(kv.get('Pri') or 0),
                        'areas': [area_name],
                        'status': 'Active'
                    }
        if emp_map:
            upsert_employees(emp_map, source='adms', preserve_existing_dept=True, merge_areas=True)
        return "OK"

    return "OK"


def handle_adms_getrequest(sn):
    """Returns next pending ADMS command for a device if queued."""
    init_db()
    sn = str(sn or '').strip()
    if not sn:
        return "OK"
    conn = get_conn()
    try:
        now_iso = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        conn.execute(
            "UPDATE devices SET last_status = 'online', last_error = NULL, last_sync_at = ?, "
            "comm_mode = 'adms_local', status_note = 'Connected via Local ADMS Push' WHERE sn = ?",
            (now_iso, sn)
        )
        rows = conn.execute(
            "SELECT id, command FROM adms_commands WHERE terminal_sn = ? AND status = 'pending' ORDER BY id ASC LIMIT 20",
            (sn,)
        ).fetchall()
        if not rows:
            conn.commit()
            return "OK"
        cmds = []
        ids = []
        for r in rows:
            cmds.append(f"C:{r['id']}:{r['command']}")
            ids.append(r['id'])
        conn.execute(
            f"UPDATE adms_commands SET status = 'sent', sent_at = ? WHERE id IN ({','.join('?' for _ in ids)})",
            [now_iso] + ids
        )
        conn.commit()
        return "\n".join(cmds)
    finally:
        conn.close()


def handle_adms_devicecmd(raw_body):
    init_db()
    now_iso = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn = get_conn()
    try:
        for line in (raw_body or '').splitlines():
            if 'ID=' in line:
                for token in line.split('&'):
                    if token.startswith('ID='):
                        cid = token[3:].strip()
                        if cid.isdigit():
                            conn.execute(
                                "UPDATE adms_commands SET status = 'ack', ack_at = ? WHERE id = ?",
                                (now_iso, int(cid))
                            )
        conn.commit()
    finally:
        conn.close()
    return "OK"


# ==============================================================================
# Background Sync Runner
# ==============================================================================
def get_sync_status():
    return dict(_sync_status)


def trigger_async_sync(upstream_check_fn, get_client_fn, mode='auto', days_back=31):
    """Starts a non-blocking background sync if one isn't already running."""
    if _sync_status['running']:
        return False, "Sync already in progress."

    def _worker():
        with _sync_lock:
            _sync_status.update({
                'running': True,
                'phase': mode,
                'message': 'Syncing data...',
                'started_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'last_error': None
            })
            try:
                up_client = None
                up = upstream_check_fn(force=True) if callable(upstream_check_fn) else {'online': False}
                if up.get('online') and callable(get_client_fn):
                    try:
                        up_client = get_client_fn()
                    except Exception:
                        up_client = None

                if mode in ('auto', 'upstream', 'backfill') and up_client is not None:
                    if mode == 'backfill':
                        _sync_status['message'] = 'Backfilling full historical punches from original portal...'
                        sync_from_upstream(up_client, start_date_override='2026-02-16', sync_metadata=True)
                    else:
                        _sync_status['message'] = 'Syncing employees, areas & punches from original portal...'
                        sync_from_upstream(up_client, days_back=days_back)
                    process_pending_upstream_onboarding(up_client)

                if mode in ('auto', 'devices', 'devices_users'):
                    include_att = (mode != 'devices_users')
                    _sync_status['message'] = 'Pulling data from local biometric devices...'
                    sync_from_local_devices(include_attendance=include_att, upstream_client=up_client)

                _sync_status['message'] = 'Sync completed.'
            except Exception as e:
                _sync_status['last_error'] = str(e)
                _sync_status['message'] = f'Sync error: {e}'
            finally:
                _sync_status['running'] = False
                _sync_status['phase'] = 'idle'
                _sync_status['finished_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return True, "Background sync started."


def start_background_scheduler(upstream_check_fn, get_client_fn):
    """
    Continuous background sync daemon:
    - When Original Portal is UP: fast 2-day delta sync every 2 minutes (keeps MAIN1 near real-time)
      + full metadata sync every 30 minutes + auto-catchup & pending-onboarding push on recovery.
    - When Original Portal is DOWN: pulls local devices (MAIN 2, TELESALES, CEASED) every 5 minutes.
    """
    init_db()

    def _loop():
        time.sleep(4)
        prev_online = None
        last_delta_sync = 0.0
        last_meta_sync = 0.0
        last_device_sync = 0.0
        last_license_tick = 0.0

        while True:
            try:
                now_ts = time.time()
                # Periodic license verification (Client) / GitHub registry sync (Master)
                try:
                    import license_manager
                    if now_ts - last_license_tick >= 1800:
                        license_manager.periodic_tick()
                        last_license_tick = now_ts
                    if not license_manager.is_access_allowed():
                        time.sleep(60)
                        continue
                except Exception as lic_err:
                    print(f"Periodic license tick warning: {lic_err}")

                up = upstream_check_fn()
                now_online = bool(up.get('online'))

                if now_online:
                    cl = get_client_fn()
                    # Recovery transition (or initial boot) -> catch up missed days + pending onboarding
                    if prev_online is False or prev_online is None:
                        last_sync_iso = get_meta('last_upstream_tx_sync')
                        catchup_days = 7
                        if last_sync_iso:
                            try:
                                last_dt = datetime.strptime(last_sync_iso[:10], '%Y-%m-%d').date()
                                catchup_days = max(2, min(31, (date.today() - last_dt).days + 2))
                            except Exception:
                                catchup_days = 7
                        sync_from_upstream(cl, days_back=catchup_days, sync_metadata=True)
                        process_pending_upstream_onboarding(cl)
                        last_delta_sync = now_ts
                        last_meta_sync = now_ts
                    elif now_ts - last_delta_sync >= 120:
                        do_meta = (now_ts - last_meta_sync >= 1800)
                        sync_from_upstream(cl, days_back=2, sync_metadata=do_meta)
                        if process_pending_upstream_onboarding(cl) > 0 and not do_meta:
                            sync_from_upstream(cl, days_back=1, sync_metadata=True)
                            last_meta_sync = now_ts
                        last_delta_sync = now_ts
                        if do_meta:
                            last_meta_sync = now_ts
                else:
                    if prev_online is None or (now_ts - last_device_sync >= 300):
                        sync_from_local_devices(include_attendance=True)
                        last_device_sync = now_ts

                prev_online = now_online
            except Exception as e:
                print(f"Periodic background sync warning: {e}")

            time.sleep(60)

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
