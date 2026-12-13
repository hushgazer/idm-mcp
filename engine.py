"""IDM COM transport and detached per-download observer. No desktop automation."""
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time
import winreg

BASE = Path(__file__).resolve().parent
STATE = Path(os.environ.get('IDM_MCP_STATE', str(Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'idm-mcp' / 'state')))
TERMINAL_STATES = {'complete','verification_failed','launch_failed','observer_failed','tracking_failed','acceptance_unconfirmed','ambiguous','stopped_by_user'}

def find_idm():
    override = os.environ.get('IDM_EXE')
    if override:
        return Path(override)
    for variable in ('ProgramFiles(x86)', 'ProgramFiles'):
        base = os.environ.get(variable)
        if base:
            candidate = Path(base) / 'Internet Download Manager' / 'IDMan.exe'
            if candidate.is_file():
                return candidate
    raise FileNotFoundError('Install IDM first, or set IDM_EXE to your IDMan.exe path')


def read(task):
    return json.loads((STATE / (task + '.json')).read_text(encoding='utf-8'))

def write(rec):
    path = STATE / (rec['task_id'] + '.json')
    tmp = path.with_suffix('.worker.tmp')
    tmp.write_text(json.dumps(rec, indent=2), encoding='utf-8')
    os.replace(tmp, path)

def ids():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\DownloadManager') as k:
            return {winreg.EnumKey(k,i) for i in range(winreg.QueryInfoKey(k)[0]) if winreg.EnumKey(k,i).isdigit()}
    except OSError:
        return set()

def entry(identity):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Software\\DownloadManager\\' + identity) as k:
            def get(n):
                try: return winreg.QueryValueEx(k,n)[0]
                except OSError: return None
            def integer(n):
                v = get(n)
                return int.from_bytes(v,'little') if isinstance(v,bytes) and len(v)<=8 else (v if isinstance(v,int) else None)
            url = get('Url0')
            return {'entry_id': identity, 'source_hash': hashlib.sha256(url.encode()).hexdigest() if isinstance(url,str) else None, 'raw_status':integer('Status'), 'total_bytes':integer('FileSize'), 'downloaded_bytes':integer('Downloaded'), 'speed_bytes_per_second':integer('Speed'), 'log_path':get('LogFileName')}
    except OSError:
        return None

def exclusively_available(path):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    h = kernel.CreateFileW(str(path),0x80000000,0,None,3,0x80,None)
    if h == ctypes.c_void_p(-1).value: return False
    kernel.CloseHandle(h)
    return True

def verification(rec, observed):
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

def run(task):
    rec = read(task)
    rec['observer_pid'] = os.getpid()
    rec['updated'] = time.time()
    write(rec)
    request_path = STATE / (task + '.request')
    if not rec.get('entry_id'):
        request = json.loads(request_path.read_text(encoding='utf-8'))
        url = request['url']
        before = ids()
        result = {}
        def send():
            import comtypes
            import comtypes.client
            from comtypes.automation import VARIANT
            comtypes.CoInitialize()
            try:
                m = comtypes.client.GetModule(str(find_idm().parent / 'idmantypeinfo.tlb'))
                obj = comtypes.client.CreateObject(m.CIDMLinkTransmitter, interface=m.ICIDMLinkTransmitter2)
                dest = Path(rec['destination'])
                obj.SendLinkToIDM2(url,'','','','','',str(dest.parent),dest.name,1,VARIANT(),VARIANT())
                result['accepted'] = True
            except Exception as error:
                result['error'] = type(error).__name__
            finally:
                comtypes.CoUninitialize()
                request_path.unlink(missing_ok=True)
        threading.Thread(target=send,daemon=True).start()
        began = time.monotonic()
        while time.monotonic()-began < 90:
            if result.get('error'):
                rec.update(state='launch_failed',error='IDM COM call failed: '+result['error'],updated=time.time())
                write(rec)
                return
            candidates = [e for i in ids()-before if (e:=entry(i)) and e['source_hash']==rec['source_hash']]
            if len(candidates)==1:
                rec['entry_id'] = candidates[0]['entry_id']
                rec['acceptance_confirmed'] = True
                break
            if len(candidates)>1:
                rec.update(state='ambiguous',error='Multiple matching IDM entries; completion will not be guessed',updated=time.time())
                write(rec)
                return
            time.sleep(0.5)
        else:
            rec.update(state='acceptance_unconfirmed',error='IDM did not create a matching entry within 90 seconds',updated=time.time())
            write(rec)
            return
    while True:
        if read(task)['state'] == 'stopped_by_user':
            return
        observed = entry(rec['entry_id'])
        if observed and observed['source_hash'] != rec['source_hash']:
            rec.update(state='tracking_failed',error='IDM entry identity changed',updated=time.time())
            write(rec)
            return
        rec['updated'] = time.time()
        if observed:
            rec['idm'] = {k:v for k,v in observed.items() if k not in ('source_hash','log_path')}
        ok, reason = verification(rec,observed)
        rec['verification_reason'] = reason
        if ok:
            rec['state'] = 'verifying'
            write(rec)
            expected_hash = rec.get('expected_sha256')
            if expected_hash:
                digest = hashlib.sha256()
                with open(rec['destination'],'rb') as f:
                    for chunk in iter(lambda:f.read(8*1024*1024),b''):
                        digest.update(chunk)
                        rec['updated'] = time.time()
                        write(rec)
                rec['actual_sha256'] = digest.hexdigest()
                if rec['actual_sha256'] != expected_hash:
                    rec.update(state='verification_failed',error='SHA-256 mismatch',updated=time.time())
                    write(rec)
                    return
            rec.update(state='complete',completed=time.time(),updated=time.time(),verified=True)
            write(rec)
            return
        if observed and observed['raw_status']==3:
            rec.update(state='verification_failed',error=reason)
            write(rec)
            return
        if not observed:
            rec.update(state='tracking_failed',error='Tracked IDM entry disappeared before verified completion')
            write(rec)
            return
        rec['state'] = 'downloading' if observed['raw_status']==1 else 'not_complete'
        write(rec)
        time.sleep(1)

if __name__ == '__main__':
    try:
        run(sys.argv[1])
    except Exception as error:
        rec = read(sys.argv[1])
        rec.update(state='observer_failed',error=type(error).__name__,updated=time.time())
        write(rec)
        raise
