"""Download engines (IDM COM + curl fallback) and the detached per-download observer.

The observer tracks live progress (percent, speed, ETA, time since last byte), detects
stalls, retries automatically, can fall back from IDM to curl, and always ends in an
explicit terminal state. No desktop automation, no clicks.
"""
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import winreg

BASE = Path(__file__).resolve().parent
STATE = Path(os.environ.get('IDM_MCP_STATE', str(Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'idm-mcp' / 'state')))
TERMINAL_STATES = {'complete', 'failed', 'cancelled',
                   # legacy states from v1 records
                   'verification_failed', 'launch_failed', 'observer_failed', 'tracking_failed',
                   'acceptance_unconfirmed', 'ambiguous', 'stopped_by_user'}
DEFAULT_STALL_SECONDS = 60
DEFAULT_MAX_RETRIES = 3
IDM_MISSING_MESSAGE = ("This PC doesn't have Internet Download Manager (IDM) installed. "
                       "Get it from https://www.internetdownloadmanager.com/download.html "
                       "(or set IDM_EXE to IDMan.exe). Until then downloads use curl instead.")
IDM_STATUS = {1: 'downloading', 3: 'complete'}


# ---------------------------------------------------------------- discovery

def find_idm():
    override = os.environ.get('IDM_EXE')
    if override:
        return Path(override)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\DownloadManager') as k:
            p = Path(winreg.QueryValueEx(k, 'ExePath')[0])
            if p.is_file():
                return p
    except OSError:
        pass
    for variable in ('ProgramFiles(x86)', 'ProgramFiles'):
        base = os.environ.get(variable)
        if base:
            candidate = Path(base) / 'Internet Download Manager' / 'IDMan.exe'
            if candidate.is_file():
                return candidate
    raise FileNotFoundError(IDM_MISSING_MESSAGE)


def idm_available():
    try:
        exe = find_idm()
        return exe.is_file() and (exe.parent / 'idmantypeinfo.tlb').is_file()
    except FileNotFoundError:
        return False


def idm_version():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\DownloadManager') as k:
            return winreg.QueryValueEx(k, 'idmvers')[0]
    except OSError:
        return None


def find_curl():
    system = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'curl.exe'
    if system.is_file():
        return str(system)
    return shutil.which('curl.exe') or shutil.which('curl')


# ---------------------------------------------------------------- state files

def read(task):
    for attempt in range(50):
        try:
            return json.loads((STATE / (task + '.json')).read_text(encoding='utf-8'))
        except (PermissionError, ValueError):
            time.sleep(0.1)
    return json.loads((STATE / (task + '.json')).read_text(encoding='utf-8'))


def write(rec):
    path = STATE / (rec['task_id'] + '.json')
    tmp = path.with_suffix('.worker.tmp')
    tmp.write_text(json.dumps(rec, indent=2), encoding='utf-8')
    for attempt in range(50):  # a reader (status check, antivirus) may hold the file for a moment
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.1)
    os.replace(tmp, path)


def control(task):
    """Commands from the MCP server (cancel) live in a separate file so the observer
    and server never overwrite each other's record."""
    p = STATE / (task + '.control')
    try:
        return json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------- IDM registry

def ids():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\DownloadManager') as k:
            return {winreg.EnumKey(k, i) for i in range(winreg.QueryInfoKey(k)[0]) if winreg.EnumKey(k, i).isdigit()}
    except OSError:
        return set()


def entry(identity):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Software\\DownloadManager\\' + identity) as k:
            def get(n):
                try: return winreg.QueryValueEx(k, n)[0]
                except OSError: return None
            def integer(n):
                v = get(n)
                return int.from_bytes(v, 'little') if isinstance(v, bytes) and len(v) <= 8 else (v if isinstance(v, int) else None)
            url = get('Url0')
            return {'entry_id': identity, 'source_hash': hashlib.sha256(url.encode()).hexdigest() if isinstance(url, str) else None,
                    'raw_status': integer('Status'), 'total_bytes': integer('FileSize'), 'downloaded_bytes': integer('Downloaded'),
                    'speed_bytes_per_second': integer('Speed'), 'log_path': get('LogFileName'), 'local_path': get('LocalPath')}
    except OSError:
        return None


def idm_temp_bytes(observed):
    """Bytes IDM has really written to its temp folder (fresher than the registry)."""
    folder = observed.get('local_path') if observed else None
    if not folder or not os.path.isdir(folder):
        return None
    try:
        return sum(e.stat().st_size for e in os.scandir(folder) if e.is_file() and not e.name.endswith('.log'))
    except OSError:
        return None


def idm_log_tail(observed, lines=3):
    path = observed.get('log_path') if observed else None
    try:
        with open(path, 'rb') as f:
            f.seek(0, 2); f.seek(max(0, f.tell() - 2000))
            text = f.read().decode('utf-8', 'replace').splitlines()
        return [l.strip() for l in text if l.strip() and not l.startswith('Time:')][-lines:]
    except (OSError, TypeError):
        return []


def exclusively_available(path):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    h = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    if h == ctypes.c_void_p(-1).value: return False
    kernel.CloseHandle(h)
    return True


def verification(rec, observed):
    """IDM completion check (unchanged rules from v1)."""
    path = Path(rec['destination'])
    if not observed or observed['raw_status'] != 3:
        return False, 'IDM has not recorded completed status'
    expected = rec.get('expected_bytes')
    if expected is None: expected = observed.get('total_bytes')
    if expected is None or observed.get('downloaded_bytes') != expected or observed.get('total_bytes') != expected:
        return False, 'IDM byte counts do not match the expected full size'
    if not path.is_file() or path.stat().st_size != expected:
        return False, 'The expected final file is absent or has a different size'
    if not exclusively_available(path):
        return False, 'The final file is still busy or inaccessible'
    return True, 'IDM completed status, full byte counts, final size and exclusive-open check all agree'


def file_verification(rec, path):
    """Completion check for curl downloads."""
    path = Path(path)
    if not path.is_file():
        return False, 'The downloaded file is missing'
    expected = rec.get('expected_bytes') or rec.get('progress', {}).get('total_bytes')
    if expected is not None and path.stat().st_size != expected:
        return False, f'File is {path.stat().st_size} bytes, expected {expected}'
    if not exclusively_available(path):
        return False, 'The final file is still busy or inaccessible'
    return True, 'curl finished cleanly and the file size matches' if expected else 'curl finished cleanly (no published size to compare)'


# ---------------------------------------------------------------- progress maths

def human_bytes(n):
    if n is None: return '?'
    n = float(n)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024


def human_time(s):
    if s is None: return '?'
    s = int(s)
    if s < 60: return f'{s}s'
    if s < 3600: return f'{s // 60}m {s % 60:02d}s'
    return f'{s // 3600}h {(s % 3600) // 60:02d}m'


class Tracker:
    """Turns raw byte samples into speed, ETA and stall information."""

    def __init__(self, stall_seconds):
        self.stall_seconds = stall_seconds
        self.samples = []  # (monotonic, bytes)
        self.last_bytes = None
        self.last_change = time.monotonic()

    def reset_stall(self):
        self.last_change = time.monotonic()
        self.samples.clear()

    def update(self, done, total, reported_speed=None):
        now = time.monotonic()
        if done is not None and done != self.last_bytes:
            self.last_bytes = done
            self.last_change = now
        if done is not None:
            self.samples.append((now, done))
        self.samples = [s for s in self.samples if now - s[0] <= 10]
        speed = None
        if len(self.samples) >= 2 and self.samples[-1][0] > self.samples[0][0]:
            speed = max(0.0, (self.samples[-1][1] - self.samples[0][1]) / (self.samples[-1][0] - self.samples[0][0]))
        if (speed is None or speed == 0) and reported_speed and now - self.last_change < 5:
            speed = float(reported_speed)
        idle = now - self.last_change
        percent = round(done * 100 / total, 1) if done is not None and total else None
        eta = (total - done) / speed if speed and total and done is not None and total > done else None
        return {'downloaded_bytes': done, 'total_bytes': total, 'percent': percent,
                'speed_bytes_per_second': round(speed) if speed is not None else None,
                'eta_seconds': round(eta) if eta is not None else None,
                'seconds_since_progress': round(idle, 1), 'stalled': idle >= self.stall_seconds}


def summary(rec):
    p = rec.get('progress') or {}
    engine = rec.get('engine', 'idm').upper()
    st = rec.get('state')
    if st == 'complete':
        return f'Done via {engine}: {human_bytes(p.get("downloaded_bytes") or rec.get("expected_bytes"))} saved and verified.'
    if st in ('failed', 'cancelled'):
        return f'{st.capitalize()}: {rec.get("error") or "no reason recorded"}'
    parts = [f'{engine} {st}']
    if p.get('percent') is not None: parts.append(f'{p["percent"]}%')
    parts.append(f'{human_bytes(p.get("downloaded_bytes"))} of {human_bytes(p.get("total_bytes"))}')
    if p.get('speed_bytes_per_second'): parts.append(f'{human_bytes(p["speed_bytes_per_second"])}/s')
    if p.get('eta_seconds') is not None: parts.append(f'about {human_time(p["eta_seconds"])} left')
    if p.get('seconds_since_progress', 0) >= 10: parts.append(f'no new bytes for {human_time(p["seconds_since_progress"])}')
    if rec.get('retries'): parts.append(f'retry {rec["retries"]}/{rec.get("max_retries")}')
    return ', '.join(parts)


# ---------------------------------------------------------------- engines

def idm_send(url, dest):
    """Hand a URL to IDM over COM with the 'no confirmation' flag. Returns error name or None."""
    result = {}
    def send():
        import comtypes
        import comtypes.client
        from comtypes.automation import VARIANT
        comtypes.CoInitialize()
        try:
            m = comtypes.client.GetModule(str(find_idm().parent / 'idmantypeinfo.tlb'))
            obj = comtypes.client.CreateObject(m.CIDMLinkTransmitter, interface=m.ICIDMLinkTransmitter2)
            obj.SendLinkToIDM2(url, '', '', '', '', '', str(dest.parent), dest.name, 1, VARIANT(), VARIANT())
        except Exception as error:
            result['error'] = type(error).__name__ + ': ' + str(error)[:200]
        finally:
            comtypes.CoUninitialize()
            result['done'] = True
    t = threading.Thread(target=send, daemon=True)
    t.start()
    t.join(30)
    if not result.get('done'):
        return 'IDM COM call did not return within 30 seconds'
    return result.get('error')


class Cancelled(Exception):
    pass


class Observer:
    def __init__(self, task):
        self.task = task
        self.rec = read(task)
        self.url = json.loads((STATE / (task + '.request')).read_text(encoding='utf-8'))['url']
        self.dest = Path(self.rec['destination'])
        self.tracker = Tracker(self.rec.get('stall_seconds', DEFAULT_STALL_SECONDS))

    def save(self, **changes):
        self.rec.update(changes)
        self.rec['updated'] = time.time()
        self.rec['summary'] = summary(self.rec)
        write(self.rec)

    def log(self, message):
        self.rec.setdefault('events', []).append({'t': round(time.time()), 'msg': message})
        self.rec['events'] = self.rec['events'][-30:]

    def check_cancel(self):
        if control(self.task).get('cancel'):
            raise Cancelled()

    def finish(self, state, error=None, **extra):
        if error: self.log(error)
        self.save(state=state, error=error, finished=time.time(), **extra)
        if state == 'complete':  # keep the link for retry_download after a failure
            (STATE / (self.task + '.request')).unlink(missing_ok=True)

    # ---- IDM
    def run_idm(self):
        before = ids()
        err = idm_send(self.url, self.dest)
        if err:
            return 'IDM refused the link (' + err + ')'
        began = time.monotonic()
        entry_id = None
        while time.monotonic() - began < 90:
            self.check_cancel()
            if self.rec.get('entry_id'):
                e = entry(self.rec['entry_id'])
                if e and e['source_hash'] == self.rec['source_hash']:
                    entry_id = self.rec['entry_id']
                    break
            cands = [e for i in ids() - before if (e := entry(i)) and e['source_hash'] == self.rec['source_hash']]
            if len(cands) == 1:
                entry_id = cands[0]['entry_id']
                break
            if len(cands) > 1:
                return 'IDM made several matching entries; will not guess which is ours'
            self.save(state='waiting_for_idm')
            time.sleep(0.5)
        if not entry_id:
            return 'IDM did not create a download entry within 90 seconds (a pop-up may be waiting in IDM)'
        self.rec['entry_id'] = entry_id
        self.rec['acceptance_confirmed'] = True
        self.log(f'IDM accepted the link (entry {entry_id})')
        self.tracker.reset_stall()
        while True:
            self.check_cancel()
            observed = entry(entry_id)
            if not observed:
                return 'The IDM entry disappeared (deleted in IDM?)'
            if observed['source_hash'] != self.rec['source_hash']:
                return 'The IDM entry now points at a different link'
            total = self.rec.get('expected_bytes') or observed.get('total_bytes')
            done = observed.get('downloaded_bytes')
            temp = idm_temp_bytes(observed) if observed['raw_status'] != 3 else None
            if temp is not None and (done is None or temp > done):
                done = temp
            prog = self.tracker.update(done, total, observed.get('speed_bytes_per_second'))
            self.rec['idm_log_tail'] = idm_log_tail(observed)
            self.rec['progress'] = prog
            self.rec['idm'] = {k: v for k, v in observed.items() if k not in ('source_hash', 'log_path', 'local_path')}
            ok, reason = verification(self.rec, observed)
            self.rec['verification_reason'] = reason
            if ok:
                return None
            if observed['raw_status'] == 3:
                return 'IDM says finished but the check failed: ' + reason
            if prog['stalled']:
                hint = ' (IDM log: ' + ' / '.join(self.rec['idm_log_tail']) + ')' if self.rec.get('idm_log_tail') else ''
                return f'stalled: no new bytes for {human_time(prog["seconds_since_progress"])}{hint}'
            self.save(state='downloading' if observed['raw_status'] == 1 else ('finishing' if (prog['percent'] or 0) >= 100 else 'paused_or_queued'))
            time.sleep(1)

    # ---- curl
    def run_curl(self):
        curl = find_curl()
        if not curl:
            return 'curl is not available on this PC'
        part = self.dest.with_name(self.dest.name + '.part')
        self.rec['partial_path'] = str(part)
        total = self.rec.get('expected_bytes')
        if not total:
            try:
                head = subprocess.run([curl, '-sIL', '--max-time', '20', self.url], capture_output=True, text=True, timeout=30,
                                      creationflags=subprocess.CREATE_NO_WINDOW)
                lengths = [l.split(':', 1)[1].strip() for l in head.stdout.splitlines() if l.lower().startswith('content-length:')]
                if lengths and lengths[-1].isdigit() and int(lengths[-1]) > 0:
                    total = int(lengths[-1])
            except (OSError, subprocess.SubprocessError):
                pass
        args = [curl, '-L', '-C', '-', '--fail', '--silent', '--show-error', '--connect-timeout', '30', '-o', str(part), self.url]
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        self.rec['curl_pid'] = proc.pid
        self.tracker.reset_stall()
        try:
            while proc.poll() is None:
                self.check_cancel()
                done = part.stat().st_size if part.is_file() else 0
                self.rec['progress'] = prog = self.tracker.update(done, total)
                if prog['stalled']:
                    proc.kill()
                    return f'stalled: no new bytes for {human_time(prog["seconds_since_progress"])}'
                self.save(state='downloading')
                time.sleep(1)
        except Cancelled:
            proc.kill()
            raise
        err = (proc.stderr.read() or b'').decode(errors='replace').strip()
        if proc.returncode == 33 and part.is_file():  # range not satisfiable: already complete
            proc.returncode = 0
        if proc.returncode != 0:
            return f'curl exit code {proc.returncode}: {err[:200]}'
        done = part.stat().st_size if part.is_file() else 0
        self.rec['progress'] = self.tracker.update(done, total or done)
        if total and done != total:
            return f'curl finished but file is {done} bytes, expected {total}'
        if self.dest.exists():
            return 'Destination appeared while curl was running; not overwriting it'
        os.replace(part, self.dest)
        self.rec['expected_bytes'] = self.rec.get('expected_bytes') or done
        ok, reason = file_verification(self.rec, self.dest)
        self.rec['verification_reason'] = reason
        return None if ok else reason

    # ---- main loop
    def run(self):
        self.rec['observer_pid'] = os.getpid()
        self.rec.setdefault('retries', 0)
        self.rec.setdefault('max_retries', DEFAULT_MAX_RETRIES)
        if not self.rec.get('engine'):
            self.rec['engine'] = 'idm' if idm_available() else 'curl'
        self.save(state='starting', error=None)
        while True:
            try:
                problem = self.run_idm() if self.rec['engine'] == 'idm' else self.run_curl()
            except Cancelled:
                self.finish('cancelled', 'Cancelled on request')
                return
            if problem is None:
                break
            self.log(f'{self.rec["engine"].upper()}: {problem}')
            if self.rec['retries'] < self.rec['max_retries']:
                self.rec['retries'] += 1
                self.save(state='retrying', error=problem)
                time.sleep(min(5 * self.rec['retries'], 20))
                continue
            if self.rec['engine'] == 'idm' and self.rec.get('allow_curl_fallback', True) and find_curl():
                self.log('IDM kept failing; switching to curl')
                self.rec.update(engine='curl', retries=0, fallback_used=True)
                self.save(state='retrying', error=problem)
                continue
            self.finish('failed', f'Gave up after {self.rec["retries"]} retries. Last problem: {problem}')
            return
        expected_hash = self.rec.get('expected_sha256')
        if expected_hash:
            self.save(state='verifying')
            digest = hashlib.sha256()
            with open(self.dest, 'rb') as f:
                for chunk in iter(lambda: f.read(8 * 1024 * 1024), b''):
                    digest.update(chunk)
            self.rec['actual_sha256'] = digest.hexdigest()
            if self.rec['actual_sha256'] != expected_hash:
                self.finish('failed', 'SHA-256 mismatch: the file is not the published one')
                return
        self.log('Verified complete')
        self.finish('complete', completed=time.time(), verified=True)


def run(task):
    Observer(task).run()


if __name__ == '__main__':
    try:
        run(sys.argv[1])
    except Exception as error:
        rec = read(sys.argv[1])
        rec.update(state='failed', error='Observer crashed: ' + type(error).__name__ + ': ' + str(error)[:200], updated=time.time())
        rec['summary'] = summary(rec)
        write(rec)
        raise
