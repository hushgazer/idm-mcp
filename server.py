"""Local stdio MCP: nonblocking IDM handoff and conservative file verification."""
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
import winreg
from mcp.server.fastmcp import FastMCP

BASE = Path(__file__).resolve().parent
STATE = Path(os.environ.get('IDM_MCP_STATE', str(Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'idm-mcp' / 'state')))
from engine import find_idm, TERMINAL_STATES
LOCK = threading.RLock()
mcp = FastMCP('idm', instructions='Use IDM COM for direct HTTP(S) downloads. Start returns immediately. Launch the returned notification_command once with Bash run_in_background=true so Claude receives a native background task completion. Never wait in foreground. Completion requires IDM completed status and validated final file; optional SHA256 is checked by the detached observer. No desktop automation. Pause/resume unsupported.')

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
            raise RuntimeError('Another IDM handoff is being saved; retry this call shortly') from None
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
    tmp.replace(path)

def load(task_id):
    return json.loads(record_path(task_id).read_text(encoding='utf-8'))

@mcp.tool()
def start_download(url: str, destination: str, expected_bytes: int | None = None, expected_sha256: str | None = None) -> dict:
    """Hand a direct HTTP(S) URL to IDM and return a tracking ID immediately. Destination must be an absolute NEW file path. expected_bytes is the known full file size, not a compressed transfer size. Does not wait or claim IDM accepted/completed the transfer."""
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or any(c in url for c in '\r\n\x00') or parsed.username or parsed.password:
        raise ValueError('Use an HTTP(S) URL without embedded credentials or control characters')
    dest = Path(destination)
    if not dest.is_absolute() or not dest.name or any(c in dest.name for c in '<>:"|?*') or dest.name.endswith((' ', '.')) or dest.is_reserved():
        raise ValueError('Use an absolute Windows destination with a valid filename')
    if expected_bytes is not None and expected_bytes < 0:
        raise ValueError('expected_bytes must be zero or greater')
    if not find_idm().is_file():
        raise FileNotFoundError('IDM executable is missing')
    dest = dest.resolve()
    source_hash = hashlib.sha256(url.encode()).hexdigest()
    from engine import ids, entry
    for identity in ids():
        observed = entry(identity)
        if observed and observed['source_hash'] == source_hash and observed['raw_status'] == 1:
            raise ValueError('IDM already has an active transfer for this exact URL')
    with state_lock():
        if dest.exists():
            raise FileExistsError('Destination already exists; select a new filename')
        STATE.mkdir(parents=True, exist_ok=True)
        for p in STATE.glob('*.json'):
            old = json.loads(p.read_text(encoding='utf-8'))
            if old.get('source_hash') == source_hash and old['state'] not in TERMINAL_STATES:
                raise ValueError('This exact URL already has a tracked unfinished download')
            if os.path.normcase(old['destination']) == os.path.normcase(str(dest)):
                raise ValueError('Destination already tracked; check its existing task instead')
        dest.parent.mkdir(parents=True, exist_ok=True)
        if expected_sha256 is not None and not re.fullmatch(r'[0-9a-fA-F]{64}',expected_sha256):
            raise ValueError('expected_sha256 must contain exactly 64 hexadecimal characters')
        record = {'task_id': uuid.uuid4().hex, 'destination': str(dest), 'expected_bytes': expected_bytes, 'expected_sha256': expected_sha256.lower() if expected_sha256 else None, 'source_hash':hashlib.sha256(url.encode()).hexdigest(), 'created': time.time(), 'state': 'starting'}
        save(record)
        request = STATE / (record['task_id'] + '.request')
        request.write_text(json.dumps({'url':url}),encoding='utf-8')
        try:
            subprocess.Popen([sys.executable, str(BASE/'engine.py'), record['task_id']], stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,close_fds=True,creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
        except OSError:
            request.unlink(missing_ok=True)
            record['state'] = 'launch_failed'
            save(record)
            raise RuntimeError('IDM observer could not be launched') from None
    return {**record, 'message':'Detached COM handoff started. Acceptance and completion are checked by the observer.', 'notification_command':[sys.executable,str(BASE/'server.py'),'--wait',record['task_id']], 'notification_instruction':'Launch notification_command once through Bash with run_in_background=true. It exits on verified completion or a failure and lets Claude Code deliver its native background-task notification. Never run it in the foreground.'}

@mcp.tool()
def check_status(task_id: str) -> dict:
    """Return immediately with destination-file size and a matching IDM registry entry if available. IDM progress and completed status are read from the registry by the detached observer. Does not wait or probe the network."""
    record = load(task_id)
    dest = Path(record['destination'])
    age = time.time() - record.get('updated',record['created'])
    return {**record,'file_exists':dest.is_file(),'actual_bytes':dest.stat().st_size if dest.is_file() else None,'observer_fresh':age < 10,'warning':'Observer heartbeat is stale; do not assume current progress' if age>=10 and record['state'] not in TERMINAL_STATES else None}

@mcp.tool()
def verify_completion(task_id: str, expected_bytes: int | None = None) -> dict:
    """Quick size verification against a trusted expected full file size. Checks that the destination can be opened exclusively on Windows. Completion also requires IDM completed status. Optional SHA256 is checked by the background observer."""
    from engine import entry, verification
    record = load(task_id)
    if expected_bytes is not None:
        if expected_bytes < 0: raise ValueError('expected_bytes must be zero or greater')
        record['expected_bytes'] = expected_bytes
    observed = entry(record['entry_id']) if record.get('entry_id') else None
    if observed and observed['source_hash'] != record.get('source_hash'):
        return {'task_id':task_id,'verified':False,'reason':'IDM entry identity changed'}
    verified, reason = verification(record, observed)
    if record.get('expected_sha256'):
        verified = verified and record.get('state')=='complete' and record.get('actual_sha256')==record['expected_sha256']
    return {'task_id':task_id,'verified':verified,'state':record['state'],'reason':reason,'sha256_verified':bool(record.get('expected_sha256') and verified)}

@mcp.tool()
def list_downloads() -> list[dict]:
    """List at most 100 downloads created by this MCP, newest first. Does not expose URLs or unrelated IDM downloads."""
    if not STATE.exists():
        return []
    records = [json.loads(p.read_text(encoding='utf-8')) for p in STATE.glob('*.json')]
    return sorted(records, key=lambda r: r['created'], reverse=True)[:100]

if __name__ == '__main__':
    if len(sys.argv)==3 and sys.argv[1]=='--wait':
        task = sys.argv[2]
        while True:
            record = load(task)
            if record['state'] in TERMINAL_STATES:
                print(json.dumps(record),flush=True)
                sys.exit(0 if record['state']=='complete' else 1)
            if time.time()-record.get('updated',record['created'])>120:
                print('IDM observer heartbeat is stale; completion is unconfirmed',flush=True)
                sys.exit(2)
            time.sleep(1)
    else:
        mcp.run(transport='stdio')
