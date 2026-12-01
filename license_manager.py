#!/usr/bin/env python3
"""
Security Licensing Engine for easyWDMS Attendance Portal.
- Master Mode (Main Server): Identified by a gitignored `master_license.key` file.
  Generates high-entropy 30-day (or custom duration) license keys stored in local SQLite DB,
  and automatically pushes ONLY SHA-256 hashed license metadata to a dedicated GitHub
  `licenses` branch (`licenses.json`) so `main` stays clean and Main Server downtime
  has zero impact on active clients.
- Client Mode (Cloned / Installed Servers): Locks portal dashboard & APIs until activated
  with a valid key. Verifies key hashes and UTC network time against GitHub (supports both
  public raw URLs and private repos via `git fetch`), with anti-clock-tamper tracking and
  a configurable offline grace window.
"""

import os
import re
import json
import uuid
import hmac
import time
import hashlib
import secrets
import platform
import threading
import subprocess
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone

import requests

import local_engine

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = local_engine.DATA_DIR

MASTER_KEY_PATHS = [
    os.path.join(DATA_DIR, 'master_license.key'),
    os.path.join(BASE_DIR, 'master_license.key'),
]

LICENSES_BRANCH = os.environ.get('EASYWDMS_LICENSE_BRANCH', 'licenses').strip() or 'licenses'
LICENSES_FILENAME = 'licenses.json'
DEFAULT_REPO_SLUG = 'jacky1473/attendance-access'

REVERIFY_INTERVAL_SEC = int(os.environ.get('EASYWDMS_LICENSE_REVERIFY_SEC', '3600'))
OFFLINE_GRACE_HOURS = int(os.environ.get('EASYWDMS_LICENSE_GRACE_HOURS', '24'))
DEFAULT_DURATION_DAYS = 30

KEY_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
UTC_FMT = '%Y-%m-%dT%H:%M:%SZ'

_license_lock = threading.Lock()
_github_sync_lock = threading.Lock()
_cached_status = {
    'checked_ts': 0.0,
    'remote_checked_ts': 0.0,
    'result': None
}


# ==============================================================================
# Time & Hash Helpers (Python 3.6 compatible)
# ==============================================================================
def utc_now():
    return datetime.now(timezone.utc)


def format_utc(dt):
    if dt is None:
        return ''
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime(UTC_FMT)


def parse_utc(val):
    if not val:
        return None
    s = str(val).strip()
    for fmt in (UTC_FMT, '%Y-%m-%dT%H:%M:%S.%fZ', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def parse_http_date(date_hdr):
    if not date_hdr:
        return None
    try:
        dt = parsedate_to_datetime(date_hdr)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _sha256(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def hash_license_key(normalized_key):
    return _sha256('EWDM_LIC_V1:' + normalized_key)


def hash_machine_id(machine_id):
    cleaned = (machine_id or '').strip().upper()
    if not cleaned:
        return ''
    return _sha256('EWDM_MID_V1:' + cleaned)


def _get_authority_hash(master_secret):
    return _sha256('EWDM_AUTH_V1:' + master_secret)


# ==============================================================================
# Machine Fingerprinting & Local Lease Integrity
# ==============================================================================
def _raw_machine_fingerprint():
    for path in ('/etc/machine-id', '/var/lib/dbus/machine-id'):
        if os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    val = f.read().strip()
                if val:
                    return val
            except Exception:
                pass
    return '{}-{}'.format(uuid.getnode(), platform.node())


def get_machine_id():
    raw = _raw_machine_fingerprint()
    digest = _sha256('EWDM_MID_RAW:' + raw)[:12].upper()
    return 'EW-' + digest


def _local_lease_hmac_key():
    raw = _raw_machine_fingerprint()
    mid = get_machine_id()
    return hashlib.sha256(('EWDM_LOCAL_LEASE_V1:{}:{}'.format(raw, mid)).encode('utf-8')).digest()


def _sign_lease(payload):
    clean = {k: v for k, v in payload.items() if k != 'lease_hmac'}
    canonical = json.dumps(clean, sort_keys=True, separators=(',', ':'))
    sig = hmac.new(_local_lease_hmac_key(), canonical.encode('utf-8'), hashlib.sha256).hexdigest()
    clean['lease_hmac'] = sig
    return clean


def _verify_lease_signature(payload):
    if not isinstance(payload, dict):
        return False
    given = payload.get('lease_hmac', '')
    if not given:
        return False
    clean = {k: v for k, v in payload.items() if k != 'lease_hmac'}
    canonical = json.dumps(clean, sort_keys=True, separators=(',', ':'))
    expected = hmac.new(_local_lease_hmac_key(), canonical.encode('utf-8'), hashlib.sha256).hexdigest()
    return hmac.compare_digest(str(given), str(expected))


def get_monotonic_utc(network_utc=None):
    """
    Anti-clock-tamper UTC clock:
    - When online network UTC is provided, resets/updates max_seen_utc to network UTC.
    - When offline, returns max(system_utc, max_seen_utc) so turning system clock
      backward cannot bypass expiry.
    """
    sys_utc = utc_now()
    stored_max = parse_utc(local_engine.get_meta('license_max_seen_utc', ''))

    if network_utc is not None:
        effective = network_utc
        local_engine.set_meta('license_max_seen_utc', format_utc(effective))
        return effective

    effective = sys_utc
    if stored_max is not None and stored_max > effective:
        effective = stored_max
    if stored_max is None or effective > stored_max:
        local_engine.set_meta('license_max_seen_utc', format_utc(effective))
    return effective


# ==============================================================================
# Key Format & Generation
# ==============================================================================
def normalize_license_key(raw_key):
    if not raw_key:
        return ''
    cleaned = re.sub(r'[^A-Z0-9]', '', str(raw_key).strip().upper())
    if len(cleaned) != 20 or not cleaned.startswith('EWDM'):
        return ''
    return '-'.join([cleaned[0:4], cleaned[4:8], cleaned[8:12], cleaned[12:16], cleaned[16:20]])


def mask_license_key(norm_key):
    parts = (norm_key or '').split('-')
    if len(parts) == 5:
        return '{}-{}-****-****-{}'.format(parts[0], parts[1], parts[4])
    return 'EWDM-****'


def generate_license_key():
    groups = ['EWDM']
    for _ in range(4):
        groups.append(''.join(secrets.choice(KEY_ALPHABET) for _ in range(4)))
    return '-'.join(groups)


# ==============================================================================
# Master Authority Detection & Initialization
# ==============================================================================
def _read_master_file():
    env_secret = os.environ.get('EASYWDMS_MASTER_SECRET', '').strip()
    if len(env_secret) >= 32:
        return 'env:EASYWDMS_MASTER_SECRET', {'master_secret': env_secret}

    for path in MASTER_KEY_PATHS:
        if os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                secret = (data.get('master_secret') or '').strip()
                if len(secret) >= 32:
                    return path, data
            except Exception:
                pass
    return None, None


def init_master_authority(force=False):
    target_path = MASTER_KEY_PATHS[0]
    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    if os.path.exists(target_path) and not force:
        _, existing = _read_master_file()
        if existing:
            return {
                'path': target_path,
                'created': False,
                'authority_hash': _get_authority_hash(existing['master_secret'])
            }

    secret = secrets.token_hex(32)
    payload = {
        'master_secret': secret,
        'created_at': format_utc(utc_now()),
        'machine_id': get_machine_id(),
        'label': 'easyWDMS Main Server License Authority'
    }
    with open(target_path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, indent=2)
    try:
        os.chmod(target_path, 0o600)
    except Exception:
        pass

    auth_hash = _get_authority_hash(secret)
    local_engine.set_meta('license_github_authority_hash', auth_hash)
    invalidate_license_cache()
    return {
        'path': target_path,
        'created': True,
        'authority_hash': auth_hash
    }


def is_master_mode():
    _, data = _read_master_file()
    if not data:
        return False
    auth_hash = _get_authority_hash(data['master_secret'])
    known_auth = (local_engine.get_meta('license_github_authority_hash', '') or '').strip()
    if known_auth and known_auth != auth_hash:
        return False
    return True


def invalidate_license_cache():
    with _license_lock:
        _cached_status['checked_ts'] = 0.0
        _cached_status['remote_checked_ts'] = 0.0
        _cached_status['result'] = None


# ==============================================================================
# GitHub Registry Sync (Master Push & Client Fetch)
# ==============================================================================
def _run_git(args, stdin_data=None, timeout=25):
    try:
        p = subprocess.run(
            ['git'] + args,
            cwd=BASE_DIR,
            input=stdin_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout
        )
        return p.stdout.strip(), p.stderr.strip(), p.returncode
    except Exception as e:
        return '', str(e), 1


def _get_repo_slug():
    out, _, code = _run_git(['remote', 'get-url', 'origin'], timeout=5)
    if code == 0 and out:
        m = re.search(r'github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$', out.strip())
        if m:
            return m.group(1)
    return DEFAULT_REPO_SLUG


def build_public_registry_payload():
    local_engine.init_db()
    _, master_data = _read_master_file()
    if not master_data:
        raise PermissionError("Master license authority key not found on this server.")

    auth_hash = _get_authority_hash(master_data['master_secret'])
    conn = local_engine.get_conn()
    try:
        rows = conn.execute(
            'SELECT key_hash, bound_machine_hash, issued_at, expires_at, status FROM licenses ORDER BY id ASC'
        ).fetchall()
    finally:
        conn.close()

    items = []
    for r in rows:
        items.append({
            'key_hash': r['key_hash'],
            'bound_machine_hash': r['bound_machine_hash'] or '',
            'issued_at': r['issued_at'],
            'expires_at': r['expires_at'],
            'status': r['status']
        })

    return {
        'version': 1,
        'authority_hash': auth_hash,
        'updated_at': format_utc(utc_now()),
        'licenses': items
    }


def sync_registry_to_github():
    """
    Pushes hashed `licenses.json` to the dedicated `licenses` branch on origin
    using git plumbing so the `main` branch and working tree remain untouched.
    """
    if not is_master_mode():
        return {'success': False, 'error': 'Only Master Server can push license registry.'}

    with _github_sync_lock:
        try:
            payload = build_public_registry_payload()
            json_text = json.dumps(payload, indent=2, sort_keys=False) + '\n'
            readme_text = (
                "# easyWDMS Hashed License Registry\n\n"
                "Automated branch managed by the Master Server.\n"
                "Contains ONLY SHA-256 key hashes, expiry timestamps, and status flags.\n"
                "Do not edit manually.\n"
            )

            local_engine.set_meta('license_github_authority_hash', payload['authority_hash'])
            local_engine.set_meta('master_last_registry_json', json_text)

            # Create git blobs without touching working tree
            json_blob, err, code = _run_git(['hash-object', '-w', '--stdin'], stdin_data=json_text)
            if code != 0:
                raise RuntimeError('git hash-object (licenses.json) failed: ' + err)

            readme_blob, err, code = _run_git(['hash-object', '-w', '--stdin'], stdin_data=readme_text)
            if code != 0:
                raise RuntimeError('git hash-object (README.md) failed: ' + err)

            tree_input = (
                '100644 blob {}\tREADME.md\n'
                '100644 blob {}\t{}\n'
            ).format(readme_blob, json_blob, LICENSES_FILENAME)

            tree_sha, err, code = _run_git(['mktree'], stdin_data=tree_input)
            if code != 0:
                raise RuntimeError('git mktree failed: ' + err)

            # Check existing remote licenses branch for linear commit history
            parent_sha = None
            ls_out, _, ls_code = _run_git(['ls-remote', '--heads', 'origin', LICENSES_BRANCH], timeout=15)
            if ls_code == 0 and ls_out:
                parts = ls_out.split()
                if parts:
                    candidate = parts[0].strip()
                    _run_git(['fetch', 'origin', LICENSES_BRANCH], timeout=20)
                    _, _, verify_code = _run_git(['cat-file', '-e', candidate + '^{commit}'], timeout=5)
                    if verify_code == 0:
                        parent_sha = candidate

            commit_args = ['commit-tree', tree_sha]
            if parent_sha:
                commit_args += ['-p', parent_sha]
            commit_args += ['-m', 'sync: update hashed license registry ({})'.format(payload['updated_at'])]

            commit_sha, err, code = _run_git(commit_args)
            if code != 0:
                raise RuntimeError('git commit-tree failed: ' + err)

            refspec = '{}:refs/heads/{}'.format(commit_sha, LICENSES_BRANCH)
            _, push_err, push_code = _run_git(['push', 'origin', refspec], timeout=30)
            if push_code != 0:
                # Retry force push on machine-managed registry branch if non-fast-forward
                _, push_err, push_code = _run_git(['push', '--force', 'origin', refspec], timeout=30)
                if push_code != 0:
                    raise RuntimeError('git push origin {} failed: {}'.format(LICENSES_BRANCH, push_err))

            now_iso = format_utc(utc_now())
            local_engine.set_meta('license_github_last_sync_at', now_iso)
            local_engine.set_meta('license_github_last_sync_ok', '1')
            local_engine.set_meta('license_github_last_sync_error', '')
            local_engine.set_meta('license_github_commit', commit_sha[:12])
            local_engine.set_meta('license_registry_dirty', '0')

            return {
                'success': True,
                'synced_at': now_iso,
                'commit': commit_sha[:12],
                'branch': LICENSES_BRANCH,
                'license_count': len(payload['licenses'])
            }
        except Exception as e:
            now_iso = format_utc(utc_now())
            local_engine.set_meta('license_github_last_sync_at', now_iso)
            local_engine.set_meta('license_github_last_sync_ok', '0')
            local_engine.set_meta('license_github_last_sync_error', str(e))
            local_engine.set_meta('license_registry_dirty', '1')
            return {'success': False, 'error': str(e)}


def _fetch_network_utc_from_github():
    for url in ('https://api.github.com', 'https://github.com'):
        try:
            r = requests.head(url, timeout=4)
            dt = parse_http_date(r.headers.get('Date'))
            if dt is not None:
                return dt
        except Exception:
            continue
    return None


def fetch_github_registry(prefer_git=False):
    """
    Fetches `licenses.json` from GitHub `licenses` branch.
    1. Tries raw.githubusercontent.com (fast, includes HTTP Date header) unless prefer_git=True.
    2. Falls back to `git fetch origin licenses` + `git show` (works for PRIVATE repos & bypasses CDN cache!).
    Returns (registry_dict, network_utc, source_label, error_msg)
    """
    slug = _get_repo_slug()
    raw_url = 'https://raw.githubusercontent.com/{}/{}/{}?t={}'.format(
        slug, LICENSES_BRANCH, LICENSES_FILENAME, int(time.time())
    )

    raw_err = None
    if not prefer_git:
        try:
            resp = requests.get(
                raw_url,
                headers={'Cache-Control': 'no-cache', 'Pragma': 'no-cache'},
                timeout=8
            )
            net_utc = parse_http_date(resp.headers.get('Date'))
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and 'licenses' in data:
                    if data.get('authority_hash'):
                        local_engine.set_meta('license_github_authority_hash', str(data['authority_hash']))
                    return data, net_utc, 'github_raw', None
            else:
                raw_err = 'HTTP {}'.format(resp.status_code)
        except Exception as e:
            raw_err = str(e)

    # Fallback: git fetch origin <licenses> (supports private repos via SSH/token)
    try:
        _, fetch_err, fetch_code = _run_git(['fetch', 'origin', LICENSES_BRANCH], timeout=20)
        if fetch_code == 0:
            show_out, show_err, show_code = _run_git(
                ['show', 'origin/{}:{}'.format(LICENSES_BRANCH, LICENSES_FILENAME)],
                timeout=10
            )
            if show_code == 0 and show_out:
                data = json.loads(show_out)
                if isinstance(data, dict) and 'licenses' in data:
                    if data.get('authority_hash'):
                        local_engine.set_meta('license_github_authority_hash', str(data['authority_hash']))
                    net_utc = _fetch_network_utc_from_github()
                    return data, net_utc, 'git_fetch', None
            raw_err = show_err or raw_err
        else:
            raw_err = fetch_err or raw_err
    except Exception as e:
        raw_err = str(e)

    return None, None, None, (raw_err or 'Unable to reach GitHub license registry')


# ==============================================================================
# Master License Management Operations
# ==============================================================================
def _compute_master_row_status(row, now_utc):
    status = (row['status'] or 'active').lower()
    exp_dt = parse_utc(row['expires_at'])
    if status == 'revoked':
        return 'revoked', 0, 0
    if exp_dt is None:
        return 'expired', 0, 0
    diff_sec = (exp_dt - now_utc).total_seconds()
    if diff_sec <= 0:
        return 'expired', 0, 0
    days_left = int(diff_sec // 86400)
    hours_left = int(diff_sec // 3600)
    eff = 'expiring_soon' if diff_sec <= 5 * 86400 else 'active'
    return eff, days_left, hours_left


def list_licenses():
    if not is_master_mode():
        raise PermissionError("Master authority required.")
    local_engine.init_db()
    conn = local_engine.get_conn()
    try:
        rows = conn.execute('SELECT * FROM licenses ORDER BY id DESC').fetchall()
    finally:
        conn.close()

    now_utc = utc_now()
    items = []
    counts = {'total': 0, 'active': 0, 'expiring_soon': 0, 'expired': 0, 'revoked': 0}
    for r in rows:
        eff_status, days_left, hours_left = _compute_master_row_status(r, now_utc)
        counts['total'] += 1
        if eff_status == 'revoked':
            counts['revoked'] += 1
        elif eff_status == 'expired':
            counts['expired'] += 1
        elif eff_status == 'expiring_soon':
            counts['expiring_soon'] += 1
            counts['active'] += 1
        else:
            counts['active'] += 1

        items.append({
            'id': r['id'],
            'license_key': r['license_key'],
            'key_hash': r['key_hash'],
            'client_name': r['client_name'],
            'notes': r['notes'] or '',
            'bound_machine_id': r['bound_machine_id'] or '',
            'duration_days': int(r['duration_days'] or DEFAULT_DURATION_DAYS),
            'issued_at': r['issued_at'],
            'expires_at': r['expires_at'],
            'status': r['status'],
            'effective_status': eff_status,
            'days_remaining': days_left,
            'hours_remaining': hours_left,
            'revoked_at': r['revoked_at'] or '',
            'created_at': r['created_at'],
            'updated_at': r['updated_at']
        })

    return {
        'licenses': items,
        'counts': counts,
        'github_sync': {
            'branch': LICENSES_BRANCH,
            'repo': _get_repo_slug(),
            'last_sync_at': local_engine.get_meta('license_github_last_sync_at', ''),
            'last_sync_ok': local_engine.get_meta('license_github_last_sync_ok', '') == '1',
            'last_sync_error': local_engine.get_meta('license_github_last_sync_error', ''),
            'last_commit': local_engine.get_meta('license_github_commit', ''),
            'dirty': local_engine.get_meta('license_registry_dirty', '0') == '1'
        }
    }


def create_license(client_name='Client Server', duration_days=30, bound_machine_id='', notes='', auto_sync=True):
    if not is_master_mode():
        raise PermissionError("Master authority required.")
    local_engine.init_db()

    clean_name = (client_name or '').strip() or 'Client Server'
    days = int(duration_days or DEFAULT_DURATION_DAYS)
    if days < 1 or days > 3650:
        raise ValueError("Validity duration must be between 1 and 3650 days.")

    clean_mid = (bound_machine_id or '').strip().upper()
    if clean_mid and not re.match(r'^EW-[A-F0-9]{12}$', clean_mid):
        raise ValueError("Invalid Machine ID format (expected EW-XXXXXXXXXXXX or leave blank).")

    clean_notes = (notes or '').strip()
    now_dt = utc_now()
    exp_dt = now_dt + timedelta(days=days)
    now_iso = format_utc(now_dt)
    exp_iso = format_utc(exp_dt)

    raw_key = generate_license_key()
    key_hash = hash_license_key(raw_key)
    mid_hash = hash_machine_id(clean_mid) if clean_mid else ''

    conn = local_engine.get_conn()
    try:
        cur = conn.execute('''
            INSERT INTO licenses (
                license_key, key_hash, client_name, notes,
                bound_machine_id, bound_machine_hash,
                duration_days, issued_at, expires_at, status,
                revoked_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', '', ?, ?)
        ''', (
            raw_key, key_hash, clean_name, clean_notes,
            clean_mid, mid_hash,
            days, now_iso, exp_iso, now_iso, now_iso
        ))
        new_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    local_engine.set_meta('license_registry_dirty', '1')
    sync_res = sync_registry_to_github() if auto_sync else {'success': False, 'deferred': True}

    return {
        'id': new_id,
        'license_key': raw_key,
        'key_hash': key_hash,
        'client_name': clean_name,
        'bound_machine_id': clean_mid,
        'duration_days': days,
        'issued_at': now_iso,
        'expires_at': exp_iso,
        'status': 'active',
        'github_sync': sync_res
    }


def extend_license(license_id, add_days=30, auto_sync=True):
    if not is_master_mode():
        raise PermissionError("Master authority required.")
    days = int(add_days or DEFAULT_DURATION_DAYS)
    if days < 1 or days > 3650:
        raise ValueError("Extension days must be between 1 and 3650.")

    local_engine.init_db()
    conn = local_engine.get_conn()
    try:
        row = conn.execute('SELECT * FROM licenses WHERE id = ?', (int(license_id),)).fetchone()
        if not row:
            raise ValueError("License not found.")
        now_dt = utc_now()
        cur_exp = parse_utc(row['expires_at'])
        base_dt = cur_exp if (cur_exp is not None and cur_exp > now_dt) else now_dt
        new_exp = base_dt + timedelta(days=days)
        new_exp_iso = format_utc(new_exp)
        now_iso = format_utc(now_dt)
        new_dur = int(row['duration_days'] or 0) + days

        conn.execute('''
            UPDATE licenses
            SET expires_at = ?, duration_days = ?, status = 'active', revoked_at = '', updated_at = ?
            WHERE id = ?
        ''', (new_exp_iso, new_dur, now_iso, int(license_id)))
        conn.commit()
    finally:
        conn.close()

    local_engine.set_meta('license_registry_dirty', '1')
    sync_res = sync_registry_to_github() if auto_sync else {'success': False, 'deferred': True}
    return {'id': int(license_id), 'expires_at': new_exp_iso, 'github_sync': sync_res}


def set_license_status(license_id, active=True, auto_sync=True):
    if not is_master_mode():
        raise PermissionError("Master authority required.")
    local_engine.init_db()
    now_iso = format_utc(utc_now())
    new_status = 'active' if active else 'revoked'
    rev_at = '' if active else now_iso

    conn = local_engine.get_conn()
    try:
        cur = conn.execute('''
            UPDATE licenses
            SET status = ?, revoked_at = ?, updated_at = ?
            WHERE id = ?
        ''', (new_status, rev_at, now_iso, int(license_id)))
        if cur.rowcount == 0:
            raise ValueError("License not found.")
        conn.commit()
    finally:
        conn.close()

    local_engine.set_meta('license_registry_dirty', '1')
    sync_res = sync_registry_to_github() if auto_sync else {'success': False, 'deferred': True}
    return {'id': int(license_id), 'status': new_status, 'github_sync': sync_res}


def delete_license(license_id, auto_sync=True):
    if not is_master_mode():
        raise PermissionError("Master authority required.")
    local_engine.init_db()
    conn = local_engine.get_conn()
    try:
        cur = conn.execute('DELETE FROM licenses WHERE id = ?', (int(license_id),))
        if cur.rowcount == 0:
            raise ValueError("License not found.")
        conn.commit()
    finally:
        conn.close()

    local_engine.set_meta('license_registry_dirty', '1')
    sync_res = sync_registry_to_github() if auto_sync else {'success': False, 'deferred': True}
    return {'id': int(license_id), 'deleted': True, 'github_sync': sync_res}


# ==============================================================================
# Client Verification, Activation & Enforcement
# ==============================================================================
def _load_client_lease():
    raw = local_engine.get_meta('client_license_json', '')
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if _verify_lease_signature(data):
            return data
    except Exception:
        pass
    return None


def _save_client_lease(lease_dict):
    signed = _sign_lease(lease_dict)
    local_engine.set_meta('client_license_json', json.dumps(signed))
    return signed


def deactivate_client_license():
    local_engine.set_meta('client_license_json', '')
    invalidate_license_cache()
    return {'success': True}


def _evaluate_entry_against_registry(key_hash, registry, effective_utc):
    licenses = registry.get('licenses') or []
    match = None
    for entry in licenses:
        if entry.get('key_hash') == key_hash:
            match = entry
            break

    if not match:
        return False, 'not_found', 'License key not found in GitHub registry.', None

    if (match.get('status') or 'active').lower() != 'active':
        return False, 'revoked', 'This license key has been revoked by the administrator.', match

    bound_mid_hash = (match.get('bound_machine_hash') or '').strip()
    if bound_mid_hash:
        local_mid_hash = hash_machine_id(get_machine_id())
        if bound_mid_hash != local_mid_hash:
            return False, 'machine_mismatch', 'This license key is locked to another server Machine ID.', match

    exp_dt = parse_utc(match.get('expires_at'))
    if exp_dt is None or effective_utc > exp_dt:
        exp_str = match.get('expires_at') or 'unknown'
        return False, 'expired', 'This license expired on {}. Please renew from Master Dashboard.'.format(exp_str), match

    return True, 'active', 'License is active and verified.', match


def _build_client_response(licensed, reason, message, lease=None, effective_utc=None,
                           offline_grace=False, verify_source=None):
    mid = get_machine_id()
    days_left = 0
    hours_left = 0
    exp_str = ''
    issued_str = ''
    key_masked = ''
    last_verified = ''

    if lease:
        exp_str = lease.get('expires_at') or ''
        issued_str = lease.get('issued_at') or ''
        key_masked = lease.get('key_masked') or ''
        last_verified = lease.get('last_verified_utc') or ''
        exp_dt = parse_utc(exp_str)
        now_dt = effective_utc or utc_now()
        if exp_dt and exp_dt > now_dt:
            diff = (exp_dt - now_dt).total_seconds()
            days_left = int(diff // 86400)
            hours_left = int(diff // 3600)

    return {
        'licensed': bool(licensed),
        'mode': 'client',
        'reason': reason,
        'message': message,
        'machine_id': mid,
        'key_masked': key_masked,
        'issued_at': issued_str,
        'expires_at': exp_str,
        'days_remaining': days_left,
        'hours_remaining': hours_left,
        'last_verified_utc': last_verified,
        'offline_grace': bool(offline_grace),
        'offline_grace_hours': OFFLINE_GRACE_HOURS,
        'verify_source': verify_source or (lease.get('verify_source') if lease else ''),
        'expiring_soon': bool(licensed and days_left <= 5),
        'repo': _get_repo_slug(),
        'branch': LICENSES_BRANCH
    }


def activate_client_license(raw_key):
    if is_master_mode():
        return {'licensed': True, 'mode': 'master', 'message': 'Master Server does not require activation.'}

    norm_key = normalize_license_key(raw_key)
    if not norm_key:
        return _build_client_response(
            False, 'invalid_format',
            'Invalid license key format. Expected format: EWDM-XXXX-XXXX-XXXX-XXXX'
        )

    registry, net_utc, src, err = fetch_github_registry()
    if not registry:
        return _build_client_response(
            False, 'github_unreachable',
            'Cannot verify key with GitHub registry ({}). Please check internet connection.'.format(err)
        )

    effective_utc = get_monotonic_utc(net_utc)
    key_hash = hash_license_key(norm_key)
    ok, reason, msg, match = _evaluate_entry_against_registry(key_hash, registry, effective_utc)
    if not ok and src == 'github_raw':
        # Bypass raw CDN cache in case key was just created/updated seconds ago
        git_reg, git_utc, git_src, _ = fetch_github_registry(prefer_git=True)
        if git_reg is not None:
            registry = git_reg
            src = git_src
            effective_utc = get_monotonic_utc(git_utc or net_utc)
            ok, reason, msg, match = _evaluate_entry_against_registry(key_hash, registry, effective_utc)
    if not ok:
        return _build_client_response(False, reason, msg, effective_utc=effective_utc)

    lease = _save_client_lease({
        'key_hash': key_hash,
        'key_masked': mask_license_key(norm_key),
        'bound_machine_hash': match.get('bound_machine_hash') or '',
        'issued_at': match.get('issued_at') or '',
        'expires_at': match.get('expires_at') or '',
        'status': 'active',
        'last_verified_utc': format_utc(effective_utc),
        'verify_source': src or 'github',
        'authority_hash': registry.get('authority_hash') or ''
    })

    res = _build_client_response(
        True, 'active', 'License activated successfully!',
        lease=lease, effective_utc=effective_utc, verify_source=src
    )
    with _license_lock:
        now_ts = time.time()
        _cached_status['checked_ts'] = now_ts
        _cached_status['remote_checked_ts'] = now_ts
        _cached_status['result'] = res
    return res


def verify_client_license(force_remote=False):
    with _license_lock:
        now_ts = time.time()

        if is_master_mode():
            res = {
                'licensed': True,
                'mode': 'master',
                'reason': 'master_authority',
                'message': 'Running as Master License Authority Server.',
                'machine_id': get_machine_id(),
                'repo': _get_repo_slug(),
                'branch': LICENSES_BRANCH
            }
            _cached_status['checked_ts'] = now_ts
            _cached_status['result'] = res
            return res

        lease = _load_client_lease()
        if not lease:
            res = _build_client_response(
                False, 'no_license',
                'This installation is not activated. Enter a license key issued from the Master Dashboard.'
            )
            _cached_status['checked_ts'] = now_ts
            _cached_status['result'] = res
            return res

        need_remote = force_remote or (now_ts - _cached_status['remote_checked_ts'] >= REVERIFY_INTERVAL_SEC)
        if not need_remote and _cached_status['result'] is not None and (now_ts - _cached_status['checked_ts'] < 30):
            return _cached_status['result']

        if need_remote:
            registry, net_utc, src, err = fetch_github_registry()
            if registry is not None:
                effective_utc = get_monotonic_utc(net_utc)
                ok, reason, msg, match = _evaluate_entry_against_registry(
                    lease.get('key_hash', ''), registry, effective_utc
                )
                if not ok and force_remote and src == 'github_raw':
                    git_reg, git_utc, git_src, _ = fetch_github_registry(prefer_git=True)
                    if git_reg is not None:
                        registry = git_reg
                        src = git_src
                        effective_utc = get_monotonic_utc(git_utc or net_utc)
                        ok, reason, msg, match = _evaluate_entry_against_registry(
                            lease.get('key_hash', ''), registry, effective_utc
                        )
                if not ok:
                    updated_lease = _save_client_lease({
                        'key_hash': lease.get('key_hash', ''),
                        'key_masked': lease.get('key_masked', ''),
                        'bound_machine_hash': lease.get('bound_machine_hash', ''),
                        'issued_at': (match or {}).get('issued_at') or lease.get('issued_at', ''),
                        'expires_at': (match or {}).get('expires_at') or lease.get('expires_at', ''),
                        'status': reason,
                        'last_verified_utc': format_utc(effective_utc),
                        'verify_source': src or 'github',
                        'authority_hash': registry.get('authority_hash') or ''
                    })
                    res = _build_client_response(
                        False, reason, msg,
                        lease=updated_lease, effective_utc=effective_utc, verify_source=src
                    )
                    _cached_status['checked_ts'] = now_ts
                    _cached_status['remote_checked_ts'] = now_ts
                    _cached_status['result'] = res
                    return res

                updated_lease = _save_client_lease({
                    'key_hash': lease.get('key_hash', ''),
                    'key_masked': lease.get('key_masked', ''),
                    'bound_machine_hash': match.get('bound_machine_hash') or '',
                    'issued_at': match.get('issued_at') or '',
                    'expires_at': match.get('expires_at') or '',
                    'status': 'active',
                    'last_verified_utc': format_utc(effective_utc),
                    'verify_source': src or 'github',
                    'authority_hash': registry.get('authority_hash') or ''
                })
                res = _build_client_response(
                    True, 'active', 'License verified with GitHub.',
                    lease=updated_lease, effective_utc=effective_utc, verify_source=src
                )
                _cached_status['checked_ts'] = now_ts
                _cached_status['remote_checked_ts'] = now_ts
                _cached_status['result'] = res
                return res

        # Offline / local cache verification
        effective_utc = get_monotonic_utc(None)
        if (lease.get('status') or '').lower() != 'active':
            reason = lease.get('status') or 'revoked'
            res = _build_client_response(
                False, reason,
                'License is not active ({}). Re-verify or enter a valid key.'.format(reason),
                lease=lease, effective_utc=effective_utc
            )
            _cached_status['checked_ts'] = now_ts
            _cached_status['result'] = res
            return res

        bound_mid_hash = (lease.get('bound_machine_hash') or '').strip()
        if bound_mid_hash and bound_mid_hash != hash_machine_id(get_machine_id()):
            res = _build_client_response(
                False, 'machine_mismatch',
                'This license key is locked to another server Machine ID.',
                lease=lease, effective_utc=effective_utc
            )
            _cached_status['checked_ts'] = now_ts
            _cached_status['result'] = res
            return res

        exp_dt = parse_utc(lease.get('expires_at'))
        if exp_dt is None or effective_utc > exp_dt:
            res = _build_client_response(
                False, 'expired',
                'This license expired on {}. Please renew from Master Dashboard.'.format(lease.get('expires_at')),
                lease=lease, effective_utc=effective_utc
            )
            _cached_status['checked_ts'] = now_ts
            _cached_status['result'] = res
            return res

        last_ver_dt = parse_utc(lease.get('last_verified_utc'))
        if last_ver_dt is None:
            res = _build_client_response(
                False, 'verification_required',
                'Online verification with GitHub is required.',
                lease=lease, effective_utc=effective_utc
            )
            _cached_status['checked_ts'] = now_ts
            _cached_status['result'] = res
            return res

        offline_hours = (effective_utc - last_ver_dt).total_seconds() / 3600.0
        if offline_hours > OFFLINE_GRACE_HOURS:
            res = _build_client_response(
                False, 'grace_exceeded',
                'Unable to reach GitHub for over {} hours. Connect to internet and click Re-Verify.'.format(
                    OFFLINE_GRACE_HOURS
                ),
                lease=lease, effective_utc=effective_utc
            )
            _cached_status['checked_ts'] = now_ts
            _cached_status['result'] = res
            return res

        in_grace = need_remote  # remote check failed and we fell back to grace
        res = _build_client_response(
            True, 'active',
            'Active (Offline grace mode)' if in_grace else 'License active.',
            lease=lease, effective_utc=effective_utc, offline_grace=in_grace
        )
        _cached_status['checked_ts'] = now_ts
        _cached_status['result'] = res
        return res


def is_access_allowed():
    if is_master_mode():
        return True
    status = verify_client_license(force_remote=False)
    return bool(status.get('licensed'))


def periodic_tick():
    """Called periodically by background scheduler."""
    if is_master_mode():
        if local_engine.get_meta('license_registry_dirty', '0') == '1' or not local_engine.get_meta('license_github_last_sync_at', ''):
            sync_registry_to_github()
    else:
        verify_client_license(force_remote=True)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='easyWDMS License Authority CLI')
    parser.add_argument('--init-master', action='store_true', help='Initialize this server as Master License Authority')
    parser.add_argument('--sync', action='store_true', help='Push hashed license registry to GitHub licenses branch')
    parser.add_argument('--status', action='store_true', help='Show current license mode and status')
    args = parser.parse_args()

    local_engine.init_db()
    if args.init_master:
        info = init_master_authority()
        print('Master authority initialized:', json.dumps(info, indent=2))
    if args.sync:
        print('GitHub sync:', json.dumps(sync_registry_to_github(), indent=2))
    if args.status or (not args.init_master and not args.sync):
        print('Master mode:', is_master_mode())
        print('Status:', json.dumps(verify_client_license(force_remote=False), indent=2))
