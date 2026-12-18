"""Local stdio MCP: nonblocking IDM (or curl) downloads with live progress, stall detection,
automatic retries, cancel/retry tools and conservative verification."""
import json
import hashlib
import sys
from contextlib import contextmanager
import msvcrt
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import uuid
from urllib.parse import urlsplit
from mcp.server.fastmcp import FastMCP

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import engine
from engine import (STATE, TERMINAL_STATES, find_idm, idm_available, idm_version, find_curl, summary,
                    IDM_MISSING_MESSAGE, DEFAULT_STALL_SECONDS, DEFAULT_MAX_RETRIES)

LOCK = threading.RLock()
HEARTBEAT_STALE = 15
mcp = FastMCP('idm', instructions=(
    'Downloads through IDM (COM, no clicks) with automatic curl fallback. start_download returns immediately. '
    'Launch the returned notification_command once with Bash run_in_background=true; it exits when the download '
    'is complete, failed or cancelled, and prints a plain summary. check_status gives percent, speed, ETA, seconds '
    'since the last byte and a one-line summary. Stalls are detected and retried automatically; use retry_download '
    'after a failure and cancel_download to stop. Call check_idm if unsure IDM is installed.'))


@contextmanager
def state_lock():
    STATE.mkdir(parents=True, exist_ok=True)
    with LOCK, open(STATE / 'write.lock', 'a+b') as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError('Another download is being registered; retry this call shortly') from None
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def record_path(task_id):
    if not re.fullmatch(r'[0-9a-f]{32}', task_id):
        raise ValueError('Invalid task ID')
    return STATE / (task_id + '.json')


def save(record):
    STATE.mkdir(parents=True, exist_ok=True)
    path = record_path(record['task_id'])
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(record, indent=2), encoding='utf-8')
    for attempt in range(50):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            time.sleep(0.1)
    tmp.replace(path)


def load(task_id):
    record_path(task_id)
    return engine.read(task_id)


def pid_alive(pid):
    if not pid:
        return False
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    k.GetExitCodeProcess(h, ctypes.byref(code))
    k.CloseHandle(h)
    return code.value == 259  # STILL_ACTIVE


def launch_observer(task_id):
    # pythonw.exe never opens a console window; CREATE_NO_WINDOW also covers any console child it starts.
    exe = Path(sys.executable).with_name('pythonw.exe')
    if not exe.is_file():
        exe = Path(sys.executable)
    base = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    args = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    cmd = [str(exe), str(BASE / 'engine.py'), task_id]
    try:  # outlive the parent if the job allows breakaway; some hosts (CI runners) forbid it
        subprocess.Popen(cmd, creationflags=base | subprocess.CREATE_BREAKAWAY_FROM_JOB, **args)
    except OSError:
        subprocess.Popen(cmd, creationflags=base, **args)


def waiter(task_id):
    return {'notification_command': [sys.executable, str(BASE / 'server.py'), '--wait', task_id],
            'notification_instruction': 'Launch notification_command once through Bash with run_in_background=true. '
                                        'It exits when the download is complete, failed or cancelled. Never run it in the foreground.'}


def public(record):
    r = {k: v for k, v in record.items() if k not in ('source_hash', 'events')}
    r['recent_events'] = [e['msg'] for e in record.get('events', [])[-5:]]
    return r


@mcp.tool()
def check_idm() -> dict:
    """Check whether IDM is installed and usable, its version, and whether curl fallback exists."""
    ok = idm_available()
    try:
        exe = str(find_idm())
    except FileNotFoundError:
        exe = None
    return {'idm_installed': ok, 'idm_path': exe, 'idm_version': idm_version(), 'curl_available': bool(find_curl()),
            'message': 'IDM is installed and ready.' if ok else IDM_MISSING_MESSAGE}


@mcp.tool()
def start_download(url: str, destination: str, expected_bytes: int | None = None, expected_sha256: str | None = None,
                   engine_choice: str = 'auto', stall_seconds: int = DEFAULT_STALL_SECONDS,
                   max_retries: int = DEFAULT_MAX_RETRIES, allow_curl_fallback: bool = True) -> dict:
    """Start a direct HTTP(S) download and return a task ID immediately.
    destination: absolute NEW file path. expected_bytes: trusted full size if known. expected_sha256: published checksum.
    engine_choice: 'auto' (IDM if installed, else curl), 'idm' or 'curl'.
    stall_seconds: no new bytes for this long counts as stuck (then auto-retry). max_retries: retries per engine.
    allow_curl_fallback: switch to curl if IDM keeps failing."""
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or any(c in url for c in '\r\n\x00') or parsed.username or parsed.password:
        raise ValueError('Use an HTTP(S) URL without embedded credentials or control characters')
    dest = Path(destination)
    if not dest.is_absolute() or not dest.name or any(c in dest.name for c in '<>:"|?*') or dest.name.endswith((' ', '.')) or dest.is_reserved():
        raise ValueError('Use an absolute Windows destination with a valid filename')
    if expected_bytes is not None and expected_bytes < 0:
        raise ValueError('expected_bytes must be zero or greater')
    if expected_sha256 is not None and not re.fullmatch(r'[0-9a-fA-F]{64}', expected_sha256):
        raise ValueError('expected_sha256 must contain exactly 64 hexadecimal characters')
    if engine_choice not in ('auto', 'idm', 'curl'):
        raise ValueError("engine_choice must be 'auto', 'idm' or 'curl'")
    if not 10 <= stall_seconds <= 3600 or not 0 <= max_retries <= 20:
        raise ValueError('stall_seconds must be 10-3600 and max_retries 0-20')
    has_idm = idm_available()
    notice = None
    if engine_choice == 'idm' and not has_idm:
        raise FileNotFoundError(IDM_MISSING_MESSAGE)
    chosen = 'curl' if engine_choice == 'curl' or not has_idm else 'idm'
    if engine_choice == 'auto' and not has_idm:
        notice = IDM_MISSING_MESSAGE
    if chosen == 'curl' and not find_curl():
        raise FileNotFoundError('Neither IDM nor curl is available on this PC')
    dest = dest.resolve()
    source_hash = hashlib.sha256(url.encode()).hexdigest()
    if chosen == 'idm':
        for identity in engine.ids():
            observed = engine.entry(identity)
            if observed and observed['source_hash'] == source_hash and observed['raw_status'] == 1:
                raise ValueError('IDM already has an active transfer for this exact URL')
    with state_lock():
        if dest.exists():
            raise FileExistsError('Destination already exists; select a new filename')
        STATE.mkdir(parents=True, exist_ok=True)
        for p in STATE.glob('*.json'):
            old = json.loads(p.read_text(encoding='utf-8'))
            if old['state'] in TERMINAL_STATES:
                continue
            if old.get('source_hash') == source_hash:
                raise ValueError(f'This exact URL is already downloading (task {old["task_id"]})')
            if os.path.normcase(old['destination']) == os.path.normcase(str(dest)):
                raise ValueError(f'Destination already used by unfinished task {old["task_id"]}')
        dest.parent.mkdir(parents=True, exist_ok=True)
        record = {'task_id': uuid.uuid4().hex, 'destination': str(dest), 'expected_bytes': expected_bytes,
                  'expected_sha256': expected_sha256.lower() if expected_sha256 else None, 'source_hash': source_hash,
                  'created': time.time(), 'updated': time.time(), 'state': 'starting', 'engine': chosen,
                  'stall_seconds': stall_seconds, 'max_retries': max_retries, 'retries': 0,
                  'allow_curl_fallback': allow_curl_fallback}
        save(record)
        (STATE / (record['task_id'] + '.request')).write_text(json.dumps({'url': url}), encoding='utf-8')
        try:
            launch_observer(record['task_id'])
        except OSError:
            record.update(state='failed', error='Download observer could not be launched')
            save(record)
            raise RuntimeError('Download observer could not be launched') from None
    return {**public(record), 'notice': notice,
            'message': f'Started with {chosen.upper()}. Progress, stalls and retries are handled in the background.', **waiter(record['task_id'])}


@mcp.tool()
def check_status(task_id: str) -> dict:
    """Instant status: state, engine, percent, downloaded/total bytes, speed, ETA, seconds since the last new byte,
    stalled flag, retries, recent events and a one-line plain summary. Also flags a dead or frozen observer."""
    record = load(task_id)
    out = public(record)
    age = time.time() - record.get('updated', record['created'])
    out['observer_alive'] = pid_alive(record.get('observer_pid'))
    out['observer_fresh'] = age < HEARTBEAT_STALE
    out['summary'] = record.get('summary') or summary(record)
    if record['state'] not in TERMINAL_STATES and (age >= HEARTBEAT_STALE or not out['observer_alive']):
        out['warning'] = ('The background observer has stopped updating (last update '
                          f'{int(age)}s ago). Use retry_download to restart tracking.')
    return out


@mcp.tool()
def list_downloads(active_only: bool = False) -> list[dict]:
    """List up to 100 downloads made by this MCP, newest first, with a one-line summary each. URLs are never shown."""
    if not STATE.exists():
        return []
    out = []
    for p in STATE.glob('*.json'):
        try:
            r = json.loads(p.read_text(encoding='utf-8'))
        except ValueError:
            continue
        if active_only and r['state'] in TERMINAL_STATES:
            continue
        out.append({'task_id': r['task_id'], 'state': r['state'], 'engine': r.get('engine', 'idm'), 'destination': r['destination'],
                    'created': r['created'], 'summary': r.get('summary') or summary(r)})
    return sorted(out, key=lambda r: r['created'], reverse=True)[:100]


@mcp.tool()
def cancel_download(task_id: str, delete_partial: bool = True) -> dict:
    """Stop tracking a download. curl transfers are stopped immediately and their .part file removed.
    IDM transfers: tracking stops, but the entry itself must be stopped in IDM (IDM has no per-entry stop API)."""
    record = load(task_id)
    if record['state'] in TERMINAL_STATES:
        return {'task_id': task_id, 'state': record['state'], 'message': 'Already finished; nothing to cancel.'}
    (STATE / (task_id + '.control')).write_text(json.dumps({'cancel': True}), encoding='utf-8')
    for _ in range(30):
        record = load(task_id)
        if record['state'] in TERMINAL_STATES:
            break
        time.sleep(0.2)
    if record['state'] not in TERMINAL_STATES:  # observer dead: mark directly
        record.update(state='cancelled', error='Cancelled on request (observer was not running)', updated=time.time())
        save(record)
    removed = False
    part = record.get('partial_path')
    if delete_partial and part and Path(part).is_file():
        try:
            Path(part).unlink(); removed = True
        except OSError:
            pass
    msg = 'Cancelled.'
    if record.get('engine') == 'idm':
        msg += ' The IDM entry may keep running inside IDM; stop or delete it there if needed.'
    return {'task_id': task_id, 'state': record['state'], 'partial_removed': removed, 'message': msg}


@mcp.tool()
def retry_download(task_id: str, engine_choice: str = 'same', fresh_start: bool = False) -> dict:
    """Restart a failed, cancelled or frozen download (same URL and destination).
    engine_choice: 'same', 'idm' or 'curl'. fresh_start=True deletes any partial curl file and starts from zero;
    otherwise curl resumes where it stopped and IDM resumes its existing entry."""
    record = load(task_id)
    request = STATE / (task_id + '.request')
    alive = pid_alive(record.get('observer_pid'))
    if record['state'] == 'complete':
        raise ValueError('Already complete; nothing to retry')
    if record['state'] not in TERMINAL_STATES and alive:
        raise ValueError('Still running; cancel_download it first, or wait for the automatic retries')
    if not request.is_file():
        raise ValueError('The original link is no longer stored for this task; start a new download instead')
    if engine_choice not in ('same', 'idm', 'curl'):
        raise ValueError("engine_choice must be 'same', 'idm' or 'curl'")
    if engine_choice == 'idm' and not idm_available():
        raise FileNotFoundError(IDM_MISSING_MESSAGE)
    if engine_choice != 'same':
        record['engine'] = engine_choice
    if Path(record['destination']).exists():
        raise FileExistsError('The destination file now exists; check it or choose a new task')
    if fresh_start:
        if record.get('partial_path'):
            Path(record['partial_path']).unlink(missing_ok=True)
        record.pop('entry_id', None)
    (STATE / (task_id + '.control')).unlink(missing_ok=True)
    record.update(state='starting', error=None, retries=0, updated=time.time(), manual_retries=record.get('manual_retries', 0) + 1)
    save(record)
    launch_observer(task_id)
    return {**public(record), 'message': f'Restarted with {record["engine"].upper()}.', **waiter(task_id)}


@mcp.tool()
def verify_completion(task_id: str, expected_bytes: int | None = None) -> dict:
    """Recheck a finished download: final file size (against expected_bytes if given), exclusive-open check,
    IDM completed status for IDM downloads, and the stored SHA-256 result."""
    record = load(task_id)
    if expected_bytes is not None:
        if expected_bytes < 0: raise ValueError('expected_bytes must be zero or greater')
        record['expected_bytes'] = expected_bytes
    if record.get('engine', 'idm') == 'idm' and not record.get('fallback_used'):
        observed = engine.entry(record['entry_id']) if record.get('entry_id') else None
        if observed and observed['source_hash'] != record.get('source_hash'):
            return {'task_id': task_id, 'verified': False, 'reason': 'IDM entry identity changed'}
        verified, reason = engine.verification(record, observed)
    else:
        verified, reason = engine.file_verification(record, record['destination'])
    if record.get('expected_sha256'):
        verified = verified and record.get('state') == 'complete' and record.get('actual_sha256') == record['expected_sha256']
    return {'task_id': task_id, 'verified': verified, 'state': record['state'], 'reason': reason,
            'sha256_verified': bool(record.get('expected_sha256') and verified)}


@mcp.tool()
def clean_up(older_than_days: int = 7) -> dict:
    """Delete finished task records older than N days (never touches downloaded files)."""
    cutoff = time.time() - older_than_days * 86400
    removed = 0
    for p in STATE.glob('*.json'):
        try:
            r = json.loads(p.read_text(encoding='utf-8'))
        except ValueError:
            continue
        if r['state'] in TERMINAL_STATES and r.get('updated', r['created']) < cutoff:
            for ext in ('.json', '.request', '.control'):
                (STATE / (r['task_id'] + ext)).unlink(missing_ok=True)
            removed += 1
    return {'removed_records': removed}


def wait(task):
    last_print = 0
    while True:
        record = load(task)
        if record['state'] in TERMINAL_STATES:
            print(record.get('summary') or summary(record), flush=True)
            print(json.dumps(public(record)), flush=True)
            sys.exit(0 if record['state'] == 'complete' else 1)
        age = time.time() - record.get('updated', record['created'])
        if age > 60 or (age > HEARTBEAT_STALE and not pid_alive(record.get('observer_pid'))):
            print(f'STUCK: the background observer stopped updating {int(age)}s ago. '
                  f'Last status: {record.get("summary")}. Use retry_download.', flush=True)
            sys.exit(2)
        if time.time() - last_print >= 30:
            print(record.get('summary') or summary(record), flush=True)
            last_print = time.time()
        time.sleep(1)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--wait':
        wait(sys.argv[2])
    else:
        mcp.run(transport='stdio')
