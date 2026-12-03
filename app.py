#!/usr/bin/env python3
"""
easyWDMS Web GUI Dashboard
Runs on port 8083, connects to easyWDMS, provides In-Out punch analytics and Excel download.
"""

import sys
import os
import re
import json
from datetime import datetime, date, timedelta
from urllib.parse import urlparse
from flask import Flask, render_template, request, jsonify, send_file
import tempfile
import subprocess
import threading
import time
import requests

# Add local directory first so local modules take precedence over /root
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, '/root')
sys.path.insert(0, SCRIPT_DIR)

from easywdms_report import EasyWDMSClient, calculate_in_out, export_to_excel, parse_date_range, safe_emp_sort_key
import local_engine
import license_manager

app = Flask(__name__, template_folder=os.path.join(SCRIPT_DIR, 'templates'))

# Global client and cached employees
DEFAULT_HOST = os.environ.get('EASYWDMS_HOST', "http://122.176.49.74:8082").rstrip('/')
UPSTREAM_CHECK_TIMEOUT = float(os.environ.get('EASYWDMS_CHECK_TIMEOUT', '4'))
UPSTREAM_CACHE_TTL = 10  # seconds
EMPLOYEES_CACHE_FILE = "/tmp/easywdms_employees_cache.json"

client = None
cached_employees = {}
last_cache_time = None

_upstream_lock = threading.Lock()
_upstream_state = {
    'checked': False,
    'last_checked_ts': 0.0,
    'online': False,
    'host': DEFAULT_HOST,
    'error': None,
    'error_summary': None,
    'checked_at': None,
    'last_online_at': None,
    'latency_ms': None
}


def format_host_label(host_url):
    try:
        parsed = urlparse(host_url)
        return parsed.netloc or host_url
    except Exception:
        return host_url


def classify_upstream_error(exc, host_url=DEFAULT_HOST):
    host_label = format_host_label(host_url)
    msg = str(exc)
    low = msg.lower()
    if isinstance(exc, requests.exceptions.Timeout) or 'timed out' in low:
        return True, f"Original portal ({host_label}) is not responding (connection timed out).", msg
    if isinstance(exc, (requests.exceptions.ConnectionError, ConnectionError)) or any(
        k in low for k in ('connectionerror', 'max retries exceeded', 'failed to establish', 'name or service not known', 'no route to host', 'connection refused')
    ):
        if 'refused' in low:
            return True, f"Original portal ({host_label}) refused connection (server/service may be down).", msg
        return True, f"Original portal ({host_label}) is unreachable or down.", msg
    return False, msg, msg


def mark_upstream_down(summary, detail=None):
    now_ts = time.time()
    now_iso = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with _upstream_lock:
        _upstream_state.update({
            'checked': True,
            'last_checked_ts': now_ts,
            'online': False,
            'host': DEFAULT_HOST,
            'error': detail or summary,
            'error_summary': summary,
            'checked_at': now_iso,
            'latency_ms': None
        })


def save_employees_disk_cache(emps):
    if not emps:
        return
    try:
        with open(EMPLOYEES_CACHE_FILE, 'w', encoding='utf-8') as f:
            json.dump({
                'saved_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'employees': emps
            }, f)
    except Exception:
        pass


def load_employees_disk_cache():
    try:
        if os.path.exists(EMPLOYEES_CACHE_FILE):
            with open(EMPLOYEES_CACHE_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                emps = data.get('employees') or {}
                if isinstance(emps, dict) and emps:
                    return emps, data.get('saved_at')
    except Exception:
        pass
    return {}, None


def check_upstream_status(force=False):
    """Fast live reachability check against the original easyWDMS portal."""
    now_ts = time.time()
    with _upstream_lock:
        if not force and _upstream_state['checked'] and (now_ts - _upstream_state['last_checked_ts'] < UPSTREAM_CACHE_TTL):
            return dict(_upstream_state)

        host_url = DEFAULT_HOST
        host_label = format_host_label(host_url)
        now_iso = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        t0 = time.time()

        online = False
        error_summary = None
        error_detail = None
        latency_ms = None

        try:
            resp = requests.get(f"{host_url}/login/?next=/", timeout=UPSTREAM_CHECK_TIMEOUT, allow_redirects=True)
            latency_ms = int((time.time() - t0) * 1000)
            if resp.status_code < 500:
                online = True
            else:
                error_summary = f"Original portal ({host_label}) returned server error HTTP {resp.status_code}."
                error_detail = f"HTTP {resp.status_code}"
        except Exception as e:
            _, error_summary, error_detail = classify_upstream_error(e, host_url)

        _upstream_state['checked'] = True
        _upstream_state['last_checked_ts'] = time.time()
        _upstream_state['online'] = online
        _upstream_state['host'] = host_url
        _upstream_state['checked_at'] = now_iso
        _upstream_state['latency_ms'] = latency_ms
        if online:
            _upstream_state['error'] = None
            _upstream_state['error_summary'] = None
            _upstream_state['last_online_at'] = now_iso
        else:
            _upstream_state['error'] = error_detail
            _upstream_state['error_summary'] = error_summary

        return dict(_upstream_state)


def find_creds_path():
    candidates = [
        os.environ.get('EASYWDMS_CREDS'),
        os.path.join(SCRIPT_DIR, 'easyWDMS.txt'),
        '/root/easyWDMS.txt',
        os.path.expanduser('~/easyWDMS.txt')
    ]
    for p in candidates:
        if p and os.path.exists(p):
            return p
    return os.path.join(SCRIPT_DIR, 'easyWDMS.txt')

def get_client():
    global client
    if client is None or not getattr(client, 'is_logged_in', False):
        creds = find_creds_path()
        c = EasyWDMSClient(host=DEFAULT_HOST, creds_path=creds)
        c.login()
        client = c
    return client

def get_cached_employees(force_refresh=False):
    global cached_employees, last_cache_time
    now = datetime.now()
    if force_refresh or not cached_employees or (last_cache_time and (now - last_cache_time).total_seconds() > 3600):
        cl = get_client()
        try:
            emps = cl.get_employees()
            if emps:
                cached_employees = emps
                last_cache_time = now
                save_employees_disk_cache(emps)
                local_engine.upsert_employees(emps, source='upstream', preserve_existing_dept=False)
        except Exception as e:
            is_down, _, _ = classify_upstream_error(e, cl.host)
            if is_down:
                raise
            # Re-login and retry only for session/auth errors
            print(f"Failed to fetch employees: {e}, retrying with fresh login...")
            cl.login()
            emps = cl.get_employees()
            if emps:
                cached_employees = emps
                last_cache_time = now
                save_employees_disk_cache(emps)
                local_engine.upsert_employees(emps, source='upstream', preserve_existing_dept=False)
    return cached_employees

@app.before_request
def enforce_license_guard():
    path = request.path or '/'
    exempt_exact = {
        '/',
        '/api/system/health',
        '/api/system/version',
        '/api/system/check-update',
        '/api/system/update',
    }
    if path in exempt_exact or path.startswith('/api/license') or path.startswith('/static/'):
        return None

    lic = license_manager.verify_client_license(force_remote=False)
    if not lic.get('licensed'):
        return jsonify({
            'success': False,
            'license_required': True,
            'error': lic.get('message') or 'Valid license key required.',
            'license': lic
        }), 403
    return None

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/status')
def api_status():
    force = request.args.get('force') in ('true', '1')
    upstream = check_upstream_status(force=force)
    local_stats = local_engine.get_local_stats()

    if not upstream['online']:
        return jsonify({
            'status': 'down',
            'upstream_online': False,
            'failover_active': True,
            'host': upstream['host'],
            'host_label': format_host_label(upstream['host']),
            'company': getattr(client, 'company_name', None) or 'CMSAE NEW',
            'error': upstream['error_summary'],
            'details': upstream['error'],
            'checked_at': upstream['checked_at'],
            'last_online_at': upstream['last_online_at'],
            'cached_employees_count': local_stats.get('employees_count', 0),
            'local_stats': local_stats
        })

    try:
        cl = get_client()
        emps = get_cached_employees()
        return jsonify({
            'status': 'connected',
            'upstream_online': True,
            'failover_active': False,
            'host': cl.host,
            'host_label': format_host_label(cl.host),
            'company': cl.company_name,
            'username': cl.username,
            'total_employees': len(emps),
            'latency_ms': upstream['latency_ms'],
            'checked_at': upstream['checked_at'],
            'last_online_at': upstream['last_online_at'],
            'local_stats': local_stats
        })
    except Exception as e:
        is_down, summary, detail = classify_upstream_error(e, DEFAULT_HOST)
        if is_down:
            mark_upstream_down(summary, detail)
        return jsonify({
            'status': 'down' if is_down else 'error',
            'upstream_online': not is_down,
            'failover_active': is_down,
            'host': DEFAULT_HOST,
            'host_label': format_host_label(DEFAULT_HOST),
            'company': getattr(client, 'company_name', None) or 'CMSAE NEW',
            'error': summary,
            'details': detail,
            'checked_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'last_online_at': upstream.get('last_online_at'),
            'local_stats': local_stats
        })

@app.route('/api/employees')
def api_employees():
    force_refresh = request.args.get('refresh') == 'true'
    upstream = check_upstream_status(force=force_refresh)

    def _local_emp_fallback(warning_msg=None):
        emps = local_engine.get_local_employees()
        if not emps and cached_employees:
            emps = cached_employees
        if not emps:
            disk_emps, _ = load_employees_disk_cache()
            if disk_emps:
                local_engine.upsert_employees(disk_emps, source='upstream', preserve_existing_dept=True)
                emps = disk_emps
        if emps:
            emp_list = sorted(list(emps.values()), key=lambda e: safe_emp_sort_key(e['emp_code']))
            return jsonify({
                'success': True,
                'cached': True,
                'failover': True,
                'source': 'local_db',
                'upstream_down': True,
                'warning': warning_msg,
                'count': len(emp_list),
                'employees': emp_list
            })
        return None

    if not upstream['online']:
        resp = _local_emp_fallback(upstream['error_summary'])
        if resp:
            return resp
        return jsonify({
            'success': False,
            'upstream_down': True,
            'host': upstream['host'],
            'error': upstream['error_summary'],
            'details': upstream['error'],
            'checked_at': upstream['checked_at']
        }), 503

    try:
        emps = get_cached_employees(force_refresh=force_refresh)
        local_emps = local_engine.get_local_employees()
        merged = dict(emps)
        # Preserve locally modified/onboarded records so door-access edits stay intact
        for code, le in local_emps.items():
            if le.get('source') == 'local_manual' or code not in merged:
                merged[code] = le
        emp_list = sorted(list(merged.values()), key=lambda e: safe_emp_sort_key(e['emp_code']))
        return jsonify({
            'success': True,
            'cached': False,
            'failover': False,
            'source': 'upstream',
            'upstream_down': False,
            'count': len(emp_list),
            'employees': emp_list
        })
    except Exception as e:
        is_down, summary, detail = classify_upstream_error(e, DEFAULT_HOST)
        if is_down:
            mark_upstream_down(summary, detail)
            resp = _local_emp_fallback(summary)
            if resp:
                return resp
        return jsonify({
            'success': False,
            'upstream_down': is_down,
            'host': DEFAULT_HOST,
            'error': summary,
            'details': detail
        }), 503 if is_down else 500

@app.route('/api/areas')
def api_areas():
    fallback_areas = [
        {'code': 'MAIN1', 'name': 'MAIN1', 'alias': 'MAIN1', 'ip': '192.168.12.223'},
        {'code': 'MAIN 2', 'name': 'MAIN 2', 'alias': 'MAIN 2', 'ip': '192.168.12.222'},
        {'code': 'E & TELESALES', 'name': 'E & TELESALES', 'alias': 'E & TELESALES', 'ip': '192.168.12.224'},
        {'code': 'E & CEASED', 'name': 'E & CEASED', 'alias': 'E & CEASED', 'ip': '192.168.12.221'}
    ]
    upstream = check_upstream_status()
    if not upstream['online']:
        return jsonify({
            'success': True,
            'upstream_down': True,
            'count': len(fallback_areas),
            'areas': fallback_areas
        })

    try:
        cl = get_client()
        terminals = cl.get_terminals()
        area_map = {}
        for t in terminals:
            alias = (t.get('alias') or t.get('area_name') or 'Unknown').strip()
            if alias and alias not in area_map:
                area_map[alias] = {
                    'code': alias,
                    'name': alias,
                    'alias': alias,
                    'sn': t.get('sn', ''),
                    'ip': t.get('ip_address', ''),
                    'user_count': t.get('user_count', 0)
                }
        area_list = list(area_map.values())
        return jsonify({
            'success': True,
            'upstream_down': False,
            'count': len(area_list),
            'areas': area_list
        })
    except Exception:
        return jsonify({
            'success': True,
            'count': len(fallback_areas),
            'areas': fallback_areas
        })


class UpstreamDownError(Exception):
    def __init__(self, summary, detail=None, checked_at=None):
        super().__init__(summary)
        self.summary = summary
        self.detail = detail or summary
        self.checked_at = checked_at or datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _fetch_attendance_data(start_date_str, end_date_str, emp_code=None):
    """
    Fetch employees + transactions from original easyWDMS portal.
    Automatically switches to Local SQLite Failover DB if the original portal is down or unreachable.
    Returns: (company_name, emps, transactions, data_source, failover_reason)
    """
    upstream = check_upstream_status()
    if upstream['online']:
        try:
            cl = get_client()
            emps = get_cached_employees()
            try:
                transactions = cl.fetch_transactions(start_date_str, end_date_str, emp_code=emp_code)
            except Exception as fetch_exc:
                is_down, summary, detail = classify_upstream_error(fetch_exc, cl.host)
                if is_down:
                    mark_upstream_down(summary, detail)
                    raise UpstreamDownError(summary, detail)
                # Re-login and retry only on non-network/session errors
                cl.login()
                transactions = cl.fetch_transactions(start_date_str, end_date_str, emp_code=emp_code)

            # Persist fetched transactions to local DB for offline resilience
            if transactions:
                try:
                    local_engine.upsert_transactions(transactions, source='upstream')
                except Exception:
                    pass

            # Merge any locally onboarded employees
            local_emps = local_engine.get_local_employees()
            merged_emps = dict(local_emps)
            merged_emps.update(emps)
            return cl.company_name, merged_emps, transactions, 'original_portal', None
        except UpstreamDownError as ue:
            failover_reason = ue.summary
        except Exception as e:
            is_down, summary, detail = classify_upstream_error(e, DEFAULT_HOST)
            if is_down:
                mark_upstream_down(summary, detail)
                failover_reason = summary
            else:
                raise
    else:
        failover_reason = upstream['error_summary']

    # Failover Mode: serve from Local SQLite DB
    local_emps = local_engine.get_local_employees()
    if not local_emps and cached_employees:
        local_emps = cached_employees
    local_tx = local_engine.query_local_transactions(start_date_str, end_date_str, emp_code=emp_code)
    company_label = (getattr(client, 'company_name', None) or 'CMSAE NEW') + ' (Local Failover)'
    return company_label, local_emps, local_tx, 'local_failover', failover_reason


def _get_sn_alias_map():
    """Returns uppercase SN -> door alias mapping from configured local devices."""
    try:
        return {
            str(d.get('sn') or '').strip().upper(): d.get('alias')
            for d in local_engine.get_devices()
            if d.get('sn') and d.get('alias')
        }
    except Exception:
        return {}


@app.route('/api/preview', methods=['POST'])
def api_preview():
    try:
        data = request.get_json() or {}
        emp_code = data.get('emp_code')
        if emp_code == 'ALL' or emp_code == '' or not emp_code:
            emp_code = None
        else:
            emp_code = str(emp_code).strip()

        # Parse allowed areas/machines
        raw_areas = data.get('areas')
        allowed_areas = None
        if raw_areas:
            if isinstance(raw_areas, list):
                allowed_areas = [str(x).strip() for x in raw_areas if str(x).strip()]
            elif isinstance(raw_areas, str):
                allowed_areas = [x.strip() for x in raw_areas.split(',') if x.strip()]

        start_date_str = data.get('start_date')
        end_date_str = data.get('end_date')

        if not start_date_str or not end_date_str:
            return jsonify({'success': False, 'error': 'start_date and end_date are required'}), 400

        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()

        if start_date > end_date:
            return jsonify({'success': False, 'error': 'From Date cannot be after To Date'}), 400

        _, emps, transactions, data_source, failover_reason = _fetch_attendance_data(
            start_date_str, end_date_str, emp_code=emp_code
        )

        single_emp = None
        if emp_code:
            single_emp = emps.get(emp_code)
            if not single_emp:
                single_emp = {'emp_code': emp_code, 'name': f"Employee {emp_code}", 'department': '-'}

        daily_records, summary_records = calculate_in_out(
            transactions, emps, start_date, end_date,
            single_emp=single_emp, allowed_areas=allowed_areas, sn_alias_map=_get_sn_alias_map()
        )

        # Aggregate stats (Clean present / single punches, no salary penalty metrics)
        total_present_days = 0
        total_single_punch_days = 0

        for s in summary_records.values():
            total_present_days += s.get('present_days', 0)
            total_single_punch_days += s.get('single_punch_days', 0)

        return jsonify({
            'success': True,
            'data_source': data_source,
            'failover': (data_source == 'local_failover'),
            'failover_reason': failover_reason,
            'local_stats': local_engine.get_local_stats(),
            'count': len(daily_records),
            'records': daily_records,
            'summary': list(summary_records.values()),
            'stats': {
                'total_records': len(daily_records),
                'present_days': total_present_days,
                'single_punch_days': total_single_punch_days,
                'employees_count': len(summary_records)
            }
        })

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/export')
def api_export():
    wants_json = 'application/json' in (request.headers.get('Accept') or '') or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    try:
        emp_code = request.args.get('emp_code')
        is_all = request.args.get('all') == 'true' or not emp_code or emp_code == 'ALL'
        if is_all:
            emp_code = None
        else:
            emp_code = str(emp_code).strip()

        start_date_str = request.args.get('start_date')
        end_date_str = request.args.get('end_date')

        raw_areas = request.args.get('areas')
        allowed_areas = None
        if raw_areas:
            allowed_areas = [x.strip() for x in raw_areas.split(',') if x.strip()]

        if not start_date_str or not end_date_str:
            if wants_json:
                return jsonify({'success': False, 'error': 'start_date and end_date are required'}), 400
            return "start_date and end_date are required", 400

        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()

        company_name, emps, transactions, data_source, _ = _fetch_attendance_data(
            start_date_str, end_date_str, emp_code=emp_code
        )

        single_emp = None
        if emp_code:
            single_emp = emps.get(emp_code)
            if not single_emp:
                single_emp = {'emp_code': emp_code, 'name': f"Employee {emp_code}", 'department': '-'}

        daily_records, summary_records = calculate_in_out(
            transactions, emps, start_date, end_date,
            single_emp=single_emp, allowed_areas=allowed_areas, sn_alias_map=_get_sn_alias_map()
        )

        s_str = start_date.strftime('%Y%m%d')
        e_str = end_date.strftime('%Y%m%d')

        if single_emp:
            clean_name = re.sub(r'[^a-zA-Z0-9_]', '_', single_emp['name'])
            filename = f"attendance_{single_emp['emp_code']}_{clean_name}_{s_str}_{e_str}.xlsx"
        else:
            filename = f"attendance_ALL_{s_str}_{e_str}.xlsx"

        export_dir = "/tmp/easywdms_exports"
        os.makedirs(export_dir, exist_ok=True)
        output_path = os.path.join(export_dir, filename)

        machines_display = ", ".join(allowed_areas) if allowed_areas and 'ALL' not in allowed_areas else ('All Machines' if allowed_areas and 'ALL' in allowed_areas else 'MAIN1 & MAIN 2')

        meta_info = {
            'company': company_name,
            'period': f"{start_date.strftime('%d-%b-%Y')} to {end_date.strftime('%d-%b-%Y')}",
            'employee_filter': f"[{single_emp['emp_code']}] {single_emp['name']}" if single_emp else "All Employees",
            'machines': machines_display
        }

        export_to_excel(daily_records, summary_records, output_path, meta_info)

        return send_file(
            output_path,
            as_attachment=True,
            download_name=filename,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )

    except Exception as e:
        if wants_json:
            return jsonify({'success': False, 'error': str(e)}), 500
        return f"Export error: {e}", 500


# ==============================================================================
# Local Biometric Devices, Failover Sync & Employee Onboarding APIs
# ==============================================================================
def _get_online_upstream_client():
    try:
        if check_upstream_status().get('online'):
            return get_client()
    except Exception:
        pass
    return None


@app.route('/api/devices')
def api_devices():
    try:
        devices = local_engine.get_devices()
        # If any device is currently marked error/unknown while Original Server is online,
        # refresh terminal status from Original Server right away.
        if any(d.get('last_status') != 'online' for d in devices):
            up_client = _get_online_upstream_client()
            if up_client is not None:
                try:
                    local_engine.sync_terminals_from_upstream(up_client)
                    devices = local_engine.get_devices()
                except Exception:
                    pass

        safe_devices = []
        for d in devices:
            safe_devices.append({
                'alias': d['alias'],
                'sn': d['sn'],
                'ip_address': d['ip_address'],
                'area_name': d['area_name'],
                'comm_key': d['comm_key'],
                'enabled': bool(d['enabled']),
                'last_sync_at': d['last_sync_at'],
                'last_status': d['last_status'],
                'last_error': d['last_error'],
                'user_count': d['user_count'],
                'record_count': d['record_count'],
                'comm_mode': d.get('comm_mode') or '',
                'status_note': d.get('status_note') or ''
            })
        return jsonify({
            'success': True,
            'devices': safe_devices,
            'local_stats': local_engine.get_local_stats(),
            'sync_status': local_engine.get_sync_status()
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/devices/config', methods=['POST'])
def api_devices_config():
    try:
        data = request.get_json() or {}
        alias = (data.get('alias') or '').strip()
        if not alias:
            return jsonify({'success': False, 'error': 'Device alias is required'}), 400

        comm_key = data.get('comm_key')
        ip_address = data.get('ip_address')
        enabled = data.get('enabled')
        area_name = data.get('area_name')
        local_engine.update_device_config(
            alias, comm_key=comm_key, ip_address=ip_address, enabled=enabled, area_name=area_name
        )

        test_result = local_engine.test_device_connection(alias, upstream_client=_get_online_upstream_client())
        return jsonify({
            'success': test_result.get('success', False),
            'test_result': test_result,
            'devices': local_engine.get_devices()
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/devices/add', methods=['POST'])
def api_devices_add():
    try:
        data = request.get_json() or {}
        alias = (data.get('alias') or '').strip()
        ip_address = (data.get('ip_address') or '').strip()
        sn = (data.get('sn') or '').strip()
        area_name = (data.get('area_name') or alias).strip()
        comm_key = int(data.get('comm_key') or 0)
        local_engine.add_device(alias=alias, sn=sn, ip_address=ip_address, area_name=area_name, comm_key=comm_key)
        test_result = local_engine.test_device_connection(alias, upstream_client=_get_online_upstream_client())
        return jsonify({
            'success': True,
            'test_result': test_result,
            'devices': local_engine.get_devices()
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400


@app.route('/api/devices/time', methods=['POST'])
def api_devices_time():
    try:
        data = request.get_json() or {}
        alias = (data.get('alias') or '').strip()
        res = local_engine.sync_device_time(alias)
        return jsonify(res)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/devices/restart', methods=['POST'])
def api_devices_restart():
    try:
        data = request.get_json() or {}
        alias = (data.get('alias') or '').strip()
        res = local_engine.restart_device(alias)
        return jsonify(res)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/devices/push-area', methods=['POST'])
def api_devices_push_area():
    try:
        data = request.get_json() or {}
        alias = (data.get('alias') or '').strip()
        res = local_engine.push_area_employees_to_device(alias, upstream_client=_get_online_upstream_client())
        return jsonify({'success': True, **res})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/devices/test', methods=['POST'])
def api_devices_test():
    try:
        data = request.get_json() or {}
        alias = (data.get('alias') or '').strip()
        up_client = _get_online_upstream_client()
        if alias:
            res = local_engine.test_device_connection(alias, upstream_client=up_client)
            return jsonify({'success': res.get('success', False), 'results': [res]})

        results = []
        for d in local_engine.get_devices():
            if d['enabled']:
                results.append(local_engine.test_device_connection(d['alias'], upstream_client=up_client))
        return jsonify({'success': True, 'results': results})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/devices/sync', methods=['POST'])
def api_devices_sync():
    try:
        data = request.get_json() or {}
        mode = (data.get('mode') or 'auto').strip()
        days_back = int(data.get('days_back') or 31)
        started, msg = local_engine.trigger_async_sync(
            check_upstream_status, get_client, mode=mode, days_back=days_back
        )
        return jsonify({
            'success': True,
            'started': started,
            'message': msg,
            'sync_status': local_engine.get_sync_status(),
            'local_stats': local_engine.get_local_stats()
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/sync/status')
def api_sync_status():
    return jsonify({
        'success': True,
        'sync_status': local_engine.get_sync_status(),
        'local_stats': local_engine.get_local_stats()
    })


@app.route('/api/areas/manage', methods=['GET', 'POST'])
def api_areas_manage():
    try:
        if request.method == 'POST':
            data = request.get_json() or {}
            local_engine.upsert_area(data.get('area_name'), data.get('area_code', ''))
        return jsonify({'success': True, 'areas': local_engine.get_areas()})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400


@app.route('/api/departments', methods=['GET', 'POST'])
def api_departments():
    try:
        if request.method == 'POST':
            data = request.get_json() or {}
            local_engine.upsert_department(data.get('dept_name'), data.get('dept_code', ''))
        return jsonify({'success': True, 'departments': local_engine.get_departments()})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400


@app.route('/api/employees/save', methods=['POST'])
def api_employees_save():
    try:
        data = request.get_json() or {}
        emp_code = (data.get('emp_code') or '').strip()
        first_name = (data.get('first_name') or '').strip()
        last_name = (data.get('last_name') or '').strip()
        name = (data.get('name') or '').strip()
        if not emp_code or (not name and not first_name):
            return jsonify({'success': False, 'error': 'Employee Code and Name are required.'}), 400

        target_machines = data.get('areas')
        if target_machines is None:
            target_machines = data.get('machines')
        if target_machines is None:
            target_machines = ['MAIN 2']

        up_client = None
        try:
            if check_upstream_status(force=True).get('online'):
                up_client = get_client()
        except Exception:
            up_client = None

        result = local_engine.save_employee_and_door_access(
            emp_code=emp_code,
            name=name,
            first_name=first_name,
            last_name=last_name,
            department=(data.get('department') or '-').strip() or '-',
            position=(data.get('position') or '-').strip() or '-',
            card=(data.get('card_no') or data.get('card') or '').strip(),
            mobile=(data.get('mobile') or '').strip(),
            email=(data.get('email') or '').strip(),
            hire_date=(data.get('hire_date') or '').strip(),
            privilege=int(data.get('dev_privilege') if data.get('dev_privilege') is not None else (data.get('privilege') or 0)),
            status=(data.get('status') or 'Active').strip() or 'Active',
            target_machines=target_machines,
            revoke_unchecked=bool(data.get('revoke_unchecked', False)),
            sync_templates=bool(data.get('sync_templates', True)),
            record_history=True,
            upstream_client=up_client
        )
        # Keep in-memory & disk employee cache in sync immediately
        try:
            local_emps = local_engine.get_local_employees()
            if emp_code in local_emps:
                cached_employees[emp_code] = local_emps[emp_code]
                save_employees_disk_cache(cached_employees)
        except Exception:
            pass

        push_results = result.get('device_push_results', {})
        any_ok = any(v.get('success') for v in push_results.values())
        all_ok = all(v.get('success') for v in push_results.values()) if push_results else False
        return jsonify({
            'success': True,
            'all_devices_ok': all_ok,
            'any_device_ok': any_ok,
            'upstream_sync': result.get('upstream_sync'),
            'record': result
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/employees/delete', methods=['POST'])
def api_employees_delete():
    try:
        data = request.get_json() or {}
        emp_code = (data.get('emp_code') or '').strip()
        remove_from_devices = bool(data.get('remove_from_devices', True))
        if not emp_code:
            return jsonify({'success': False, 'error': 'Employee Code is required.'}), 400
        res = local_engine.delete_employee_local(emp_code, remove_from_devices=remove_from_devices)
        return jsonify({'success': True, **res})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/onboarding/list')
def api_onboarding_list():
    try:
        history = local_engine.get_onboarding_history(limit=30)
        return jsonify({'success': True, 'records': history})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/onboarding/create', methods=['POST'])
def api_onboarding_create():
    try:
        data = request.get_json() or {}
        emp_code = (data.get('emp_code') or '').strip()
        name = (data.get('name') or '').strip()
        first_name = (data.get('first_name') or '').strip()
        last_name = (data.get('last_name') or '').strip()
        if not emp_code or (not name and not first_name):
            return jsonify({'success': False, 'error': 'Employee Code and Name are required.'}), 400

        target_machines = data.get('machines')
        if target_machines is None:
            target_machines = data.get('areas') or ['MAIN 2']

        up_client = None
        try:
            if check_upstream_status().get('online'):
                up_client = get_client()
        except Exception:
            up_client = None

        result = local_engine.save_employee_and_door_access(
            emp_code=emp_code,
            name=name,
            first_name=first_name,
            last_name=last_name,
            department=(data.get('department') or '-').strip() or '-',
            position=(data.get('position') or '-').strip() or '-',
            card=(data.get('card') or data.get('card_no') or '').strip(),
            mobile=(data.get('mobile') or '').strip(),
            email=(data.get('email') or '').strip(),
            hire_date=(data.get('hire_date') or '').strip(),
            privilege=int(data.get('privilege') or data.get('dev_privilege') or 0),
            status='Active',
            target_machines=target_machines,
            revoke_unchecked=bool(data.get('revoke_unchecked', False)),
            sync_templates=bool(data.get('sync_templates', True)),
            record_history=True,
            upstream_client=up_client
        )

        push_results = result.get('device_push_results', {})
        any_ok = any(v.get('success') for v in push_results.values())
        all_ok = all(v.get('success') for v in push_results.values()) if push_results else False

        return jsonify({
            'success': True,
            'all_devices_ok': all_ok,
            'any_device_ok': any_ok,
            'record': result
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ==============================================================================
# Local ADMS / iClock HTTP Push Listener (Standalone Local Server Mode)
# ==============================================================================
@app.route('/iclock/cdata', methods=['GET', 'POST'])
def adms_cdata():
    sn = request.args.get('SN', '')
    if request.method == 'GET':
        return f"GET OPTION FROM: {sn}\nStamp=0\nOpStamp=0\nPhotoStamp=0\nErrorDelay=30\nDelay=10\nTransTimes=00:00;14:05\nTransInterval=1\nTransFlag=TransData AttLog\tOpLog\tAttPhoto\tEnrollUser\tChgUser\tEnrollFP\tChgFP\tFACE\nRealtime=1\nEncrypt=0\n", 200, {'Content-Type': 'text/plain'}
    table = request.args.get('table', '')
    raw_body = request.get_data(as_text=True) or ''
    return local_engine.handle_adms_cdata(sn, table, raw_body), 200, {'Content-Type': 'text/plain'}


@app.route('/iclock/getrequest', methods=['GET'])
def adms_getrequest():
    sn = request.args.get('SN', '')
    return local_engine.handle_adms_getrequest(sn), 200, {'Content-Type': 'text/plain'}


@app.route('/iclock/devicecmd', methods=['POST'])
def adms_devicecmd():
    raw_body = request.get_data(as_text=True) or ''
    return local_engine.handle_adms_devicecmd(raw_body), 200, {'Content-Type': 'text/plain'}

# ==============================================================================
# Git Version & Self-Update Engine
# ==============================================================================
GIT_DIR = SCRIPT_DIR if os.path.exists(os.path.join(SCRIPT_DIR, '.git')) else '/root/attendance-access'

_update_cache = {
    'last_checked': 0,
    'data': None
}

def run_git_cmd(args, timeout=25):
    try:
        p = subprocess.run(
            ['git'] + args,
            cwd=GIT_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout
        )
        return p.stdout.strip(), p.stderr.strip(), p.returncode
    except Exception as e:
        return '', str(e), 1

def get_current_git_status():
    sha, _, _ = run_git_cmd(['rev-parse', 'HEAD'])
    short_sha, _, _ = run_git_cmd(['rev-parse', '--short', 'HEAD'])
    branch, _, _ = run_git_cmd(['rev-parse', '--abbrev-ref', 'HEAD'])
    last_log, _, _ = run_git_cmd(['log', '-1', '--pretty=format:%s|||%an|||%cr|||%cd'])

    subject, author, date_rel, date_full = "", "", "", ""
    if last_log:
        parts = last_log.split('|||')
        if len(parts) > 0: subject = parts[0]
        if len(parts) > 1: author = parts[1]
        if len(parts) > 2: date_rel = parts[2]
        if len(parts) > 3: date_full = parts[3]

    return {
        'commit': sha,
        'short_commit': short_sha or (sha[:7] if sha else 'unknown'),
        'branch': branch or 'main',
        'subject': subject,
        'author': author,
        'date_relative': date_rel,
        'date_full': date_full
    }

def check_for_updates(force=False):
    global _update_cache
    now = time.time()

    # 45-second cache unless forced
    if not force and _update_cache['data'] and (now - _update_cache['last_checked'] < 45):
        return _update_cache['data']

    current = get_current_git_status()

    # Fetch latest remote refs from origin/main
    fetch_out, fetch_err, fetch_code = run_git_cmd(['fetch', 'origin', 'main'], timeout=25)
    if fetch_code != 0:
        result = {
            'success': True,
            'update_available': False,
            'error': f"Remote check failed: {fetch_err}",
            'current': current,
            'commits_behind': 0,
            'latest_commit': current['commit'],
            'latest_short_commit': current['short_commit'],
            'commits': [],
            'last_checked_iso': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        }
        return result

    remote_sha, _, _ = run_git_cmd(['rev-parse', 'origin/main'])
    remote_short_sha, _, _ = run_git_cmd(['rev-parse', '--short', 'origin/main'])
    behind_str, _, _ = run_git_cmd(['rev-list', '--count', 'HEAD..origin/main'])
    behind = int(behind_str or 0)

    commits = []
    if behind > 0 or (remote_sha and remote_sha != current['commit']):
        log_out, _, _ = run_git_cmd(['log', 'HEAD..origin/main', '--pretty=format:%h|||%s|||%an|||%cr'])
        if log_out:
            for line in log_out.splitlines():
                parts = line.split('|||')
                if len(parts) >= 2:
                    commits.append({
                        'hash': parts[0],
                        'subject': parts[1],
                        'author': parts[2] if len(parts) > 2 else '',
                        'date': parts[3] if len(parts) > 3 else ''
                    })

    update_available = (behind > 0) or (bool(remote_sha) and remote_sha != current['commit'])

    result = {
        'success': True,
        'update_available': update_available,
        'current': current,
        'latest_commit': remote_sha or current['commit'],
        'latest_short_commit': remote_short_sha or current['short_commit'],
        'commits_behind': behind,
        'commits': commits,
        'last_checked_iso': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    }

    _update_cache['last_checked'] = now
    _update_cache['data'] = result
    return result

def schedule_service_restart():
    """Restarts systemd service cleanly in a detached transient unit after a short delay."""
    cmd = "sleep 1.2 && systemctl restart easywdms-gui.service"
    try:
        subprocess.Popen(
            ["systemd-run", "--no-block", "/bin/bash", "-c", cmd],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )
    except Exception:
        subprocess.Popen(
            f"nohup bash -c '{cmd}' >/dev/null 2>&1 &",
            shell=True,
            start_new_session=True
        )

@app.route('/api/system/version')
def api_system_version():
    status = get_current_git_status()
    return jsonify({
        'success': True,
        'version': status
    })

@app.route('/api/system/check-update')
def api_system_check_update():
    force = request.args.get('force') in ('true', '1')
    info = check_for_updates(force=force)
    return jsonify(info)

@app.route('/api/system/update', methods=['POST'])
def api_system_update():
    global _update_cache
    try:
        # 1. Fetch origin main
        out, err, code = run_git_cmd(['fetch', 'origin', 'main'], timeout=30)
        if code != 0:
            return jsonify({'success': False, 'error': f"Git fetch failed: {err}"}), 500

        # 2. Reset hard to origin/main
        out, err, code = run_git_cmd(['reset', '--hard', 'origin/main'], timeout=30)
        if code != 0:
            return jsonify({'success': False, 'error': f"Git reset failed: {err}"}), 500

        # 3. Check requirements.txt if present
        req_path = os.path.join(GIT_DIR, 'requirements.txt')
        if os.path.exists(req_path):
            run_git_cmd([sys.executable, '-m', 'pip', 'install', '-r', req_path, '--quiet'], timeout=60)

        # Clear update cache
        _update_cache['data'] = None
        _update_cache['last_checked'] = 0

        new_status = get_current_git_status()

        # 4. Schedule service restart in background
        schedule_service_restart()

        return jsonify({
            'success': True,
            'message': 'System updated successfully! Service is restarting...',
            'new_version': new_status
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/system/health')
def api_system_health():
    status = get_current_git_status()
    return jsonify({
        'status': 'ok',
        'commit': status.get('short_commit'),
        'timestamp': datetime.now().isoformat()
    })


# ==============================================================================
# Security License Authority & Client Activation APIs
# ==============================================================================
@app.route('/api/license/status')
def api_license_status():
    force = request.args.get('force') in ('true', '1')
    lic = license_manager.verify_client_license(force_remote=force)
    resp = {'success': True, 'license': lic}
    if lic.get('mode') == 'master':
        try:
            master_data = license_manager.list_licenses()
            resp['summary'] = master_data.get('counts', {})
            resp['github_sync'] = master_data.get('github_sync', {})
        except Exception as e:
            resp['summary_error'] = str(e)
    return jsonify(resp)


@app.route('/api/license/activate', methods=['POST'])
def api_license_activate():
    data = request.get_json() or {}
    raw_key = data.get('license_key') or ''
    res = license_manager.activate_client_license(raw_key)
    status_code = 200 if res.get('licensed') else 400
    return jsonify({'success': bool(res.get('licensed')), 'license': res, 'error': None if res.get('licensed') else res.get('message')}), status_code


@app.route('/api/license/verify', methods=['POST'])
def api_license_verify():
    res = license_manager.verify_client_license(force_remote=True)
    return jsonify({'success': bool(res.get('licensed')), 'license': res, 'error': None if res.get('licensed') else res.get('message')})


@app.route('/api/license/deactivate', methods=['POST'])
def api_license_deactivate():
    if license_manager.is_master_mode():
        return jsonify({'success': False, 'error': 'Cannot deactivate Master Authority server.'}), 400
    license_manager.deactivate_client_license()
    lic = license_manager.verify_client_license(force_remote=False)
    return jsonify({'success': True, 'license': lic})


def _require_master_response():
    if not license_manager.is_master_mode():
        return jsonify({'success': False, 'error': 'Master Authority server access required.'}), 403
    return None


@app.route('/api/license/admin/list')
def api_license_admin_list():
    deny = _require_master_response()
    if deny:
        return deny
    try:
        data = license_manager.list_licenses()
        return jsonify({'success': True, **data})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/license/admin/create', methods=['POST'])
def api_license_admin_create():
    deny = _require_master_response()
    if deny:
        return deny
    try:
        data = request.get_json() or {}
        client_name = data.get('client_name') or 'Client Server'
        duration_days = int(data.get('duration_days') or 30)
        bound_machine_id = data.get('bound_machine_id') or ''
        notes = data.get('notes') or ''
        created = license_manager.create_license(
            client_name=client_name,
            duration_days=duration_days,
            bound_machine_id=bound_machine_id,
            notes=notes,
            auto_sync=True
        )
        return jsonify({'success': True, 'created': created})
    except ValueError as ve:
        return jsonify({'success': False, 'error': str(ve)}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/license/admin/extend', methods=['POST'])
def api_license_admin_extend():
    deny = _require_master_response()
    if deny:
        return deny
    try:
        data = request.get_json() or {}
        lic_id = int(data.get('id'))
        add_days = int(data.get('days') or 30)
        res = license_manager.extend_license(lic_id, add_days=add_days, auto_sync=True)
        return jsonify({'success': True, **res})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400


@app.route('/api/license/admin/status', methods=['POST'])
def api_license_admin_set_status():
    deny = _require_master_response()
    if deny:
        return deny
    try:
        data = request.get_json() or {}
        lic_id = int(data.get('id'))
        active = bool(data.get('active'))
        res = license_manager.set_license_status(lic_id, active=active, auto_sync=True)
        return jsonify({'success': True, **res})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400


@app.route('/api/license/admin/delete', methods=['POST'])
def api_license_admin_delete():
    deny = _require_master_response()
    if deny:
        return deny
    try:
        data = request.get_json() or {}
        lic_id = int(data.get('id'))
        res = license_manager.delete_license(lic_id, auto_sync=True)
        return jsonify({'success': True, **res})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400


@app.route('/api/license/admin/sync-github', methods=['POST'])
def api_license_admin_sync_github():
    deny = _require_master_response()
    if deny:
        return deny
    res = license_manager.sync_registry_to_github()
    code = 200 if res.get('success') else 500
    return jsonify(res), code

if __name__ == '__main__':
    local_engine.init_db()
    lic_status = license_manager.verify_client_license(force_remote=False)
    print(f"License mode: {lic_status.get('mode')} | Licensed: {lic_status.get('licensed')} ({lic_status.get('reason')})")
    if lic_status.get('mode') == 'master':
        try:
            license_manager.periodic_tick()
        except Exception as le:
            print(f"Initial license GitHub sync warning: {le}")

    # Initialize client on startup only if licensed
    if lic_status.get('licensed'):
        try:
            upstream = check_upstream_status(force=True)
            if upstream['online']:
                cl = get_client()
                print(f"easyWDMS Client connected to {cl.host} ({cl.company_name})")
                get_cached_employees()
                local_engine.sync_terminals_from_upstream(cl)
            else:
                print(f"Initial upstream warning: {upstream['error_summary']}")
        except Exception as e:
            print(f"Initial login warning: {e}")
    else:
        print("Portal is locked awaiting valid license activation.")

    # Start periodic background sync (upstream + local biometric devices)
    local_engine.start_background_scheduler(check_upstream_status, get_client)

    # Bind address: Defaults to 0.0.0.0 (direct access) or 127.0.0.1 when behind Nginx reverse proxy
    bind_host = os.environ.get('EASYWDMS_BIND_HOST', '0.0.0.0')
    print(f"Starting easyWDMS Web GUI on http://{bind_host}:8083 ...")
    app.run(host=bind_host, port=8083, debug=False)
