#!/usr/bin/env python3
"""Run the packaged Jellyfin Desktop against an isolated, credential-free web fixture."""
import argparse
import shutil
import ctypes
import functools
import http.server
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import threading
import time

def window_info(pid):
    if sys.platform == 'darwin':
        ptr = ctypes.c_void_p
        cg = ctypes.CDLL('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
        cf = ctypes.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
        cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        cg.CGWindowListCopyWindowInfo.restype = ptr
        cf.CFPropertyListCreateData.argtypes = [ptr, ptr, ctypes.c_long, ctypes.c_ulong, ptr]
        cf.CFPropertyListCreateData.restype = ptr
        cf.CFDataGetLength.argtypes = [ptr]
        cf.CFDataGetLength.restype = ctypes.c_long
        cf.CFDataGetBytePtr.argtypes = [ptr]
        cf.CFDataGetBytePtr.restype = ptr
        cf.CFRelease.argtypes = [ptr]
        info = cg.CGWindowListCopyWindowInfo(1 | 16, 0)
        if not info:
            return []
        serial = cf.CFPropertyListCreateData(None, info, 200, 0, None)
        try:
            if not serial:
                return []
            rows = plistlib.loads(ctypes.string_at(cf.CFDataGetBytePtr(serial), cf.CFDataGetLength(serial)))
            return [{'id': row['kCGWindowNumber'], 'rect': row['kCGWindowBounds'],
                     'level':row['kCGWindowLayer']} for row in rows
                    if row.get('kCGWindowOwnerPID') == pid
                    and row.get('kCGWindowBounds', {}).get('Width', 0)>150]
        finally:
            if serial:
                cf.CFRelease(serial)
            cf.CFRelease(info)
    if os.name == 'nt':
        from ctypes import wintypes as w
        u = ctypes.windll.user32
        try:
            u.SetProcessDPIAware()
        except AttributeError:
            pass
        func = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        u.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
        u.GetWindowLongW.argtypes = [w.HWND, ctypes.c_int]
        u.GetWindowRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
        u.IsWindowVisible.argtypes = [w.HWND]
        rows = []
        @func
        def add(hwnd, _):
            win_pid = w.DWORD()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if win_pid.value == pid and u.IsWindowVisible(hwnd):
                r = w.RECT()
                if u.GetWindowRect(hwnd, ctypes.byref(r)) and r.right-r.left>150:
                    rows.append(dict(id=hwnd, rect=dict(X=r.left,Y=r.top,Width=r.right-r.left,Height=r.bottom-r.top),
                                     topmost=bool(u.GetWindowLongW(hwnd,-20) & 8)))
            return True
        u.EnumWindows(add, 0)
        return rows
    return []

parser = argparse.ArgumentParser()
parser.add_argument('binary', type=Path)
parser.add_argument('--window-proof', action='store_true')
args = parser.parse_args()
root = Path(__file__).resolve().parent
home = root / 'home'
home.mkdir(exist_ok=True)
if sys.platform == 'darwin':
    data = home/'Library'/'Application Support'/'Jellyfin Media Player'
elif os.name == 'nt':
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        sys.exit('Qt 5 uses the Windows account data directory; test only in the isolated CI account.')
    data = Path(os.environ['LOCALAPPDATA'])/'JellyfinMediaPlayer'
else:
    data = home/'data'/'jellyfinmediaplayer'
data.mkdir(parents=True,exist_ok=True)
done = threading.Event()
state = {'pass': False, 'pid':None, 'windows':{}, 'errors':[]}
output = root / 'result.jsonl'
output.write_text('')
binary = args.binary.resolve()
extension = (binary.parents[1]/'Resources' if sys.platform == 'darwin' else binary.parent)/'web-client'/'extension'
plugin = (extension/'mpvVideoPlayer.js').read_bytes()

def record(data):
    line = json.dumps(data, separators=(',',':'))
    with output.open('a', encoding='utf-8') as f:
        f.write(line+'\n')
    print(line, flush=True)

class Handler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/native/mpvVideoPlayer.js':
            self.send_response(200)
            self.send_header('Content-Type','application/javascript')
            self.send_header('Content-Length',str(len(plugin)))
            self.end_headers()
            self.wfile.write(plugin)
            return
        if self.path not in ('/', '/smoke.html', '/test.mp4'):
            self.send_error(404)
            return
        if self.path == '/':
            self.path = '/smoke.html'
        super().do_GET()
    def log_message(self, fmt, *values):
        pass
    def do_POST(self):
        if self.path != '/report':
            self.send_error(404)
            return
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        phase = data['phase']
        if not phase.startswith('PIP_SMOKE_'):
            try:
                native = window_info(state['pid'])
                data['native'] = native
                row = max(native, key=lambda a:a['rect']['Width']*a['rect']['Height'],default=None)
                if row:
                    state['windows'][phase] = row
            except Exception as e:
                data['windowError'] = repr(e)
        if phase == 'PIP_SMOKE_PASS':
            if args.window_proof:
                windows = state['windows']
                before, pip, restored = (windows.get(k) for k in ('playing-normal','playing-pip','restored-window'))
                if not all((before,pip,restored)):
                    state['errors'].append('missing native window snapshots')
                else:
                    b,p,r = [w['rect'] for w in (before,pip,restored)]
                    if p['Width'] >= .75*b['Width'] or p['Height'] >= .85*b['Height']:
                        state['errors'].append('native PiP window did not shrink')
                    if abs(b['Width']-r['Width'])>4 or abs(b['Height']-r['Height'])>4 or abs(b['X']-r['X'])>4 or abs(b['Y']-r['Y'])>4:
                        state['errors'].append('native window geometry did not restore')
                    if os.name == 'nt' and (not pip.get('topmost') or restored.get('topmost')):
                        state['errors'].append('native HWND always-on-top flag did not toggle')
                    if sys.platform == 'darwin' and (pip.get('level',0)<=before.get('level',0)
                                                     or restored.get('level')!=before.get('level')):
                        state['errors'].append('native macOS window level did not restore')
            if state['errors']:
                data['phase']='PIP_SMOKE_FAIL'
                data['errors']=state['errors']
            else:
                state['pass']=True
        record(data)
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.end_headers()
        self.wfile.write(b'{}')
        if phase.startswith('PIP_SMOKE_'):
            done.set()

with http.server.ThreadingHTTPServer(('127.0.0.1',0),functools.partial(Handler,directory=root)) as server:
    threading.Thread(target=server.serve_forever,daemon=True).start()
    url = f'http://127.0.0.1:{server.server_port}/'
    conf = {'version':7,'sections':{'path':{'startupurl_desktop':url},'main':{'checkForUpdates':False,'listenForRemoteControl':False}}}
    conf_file = data/'jellyfinmediaplayer.conf'
    if os.name == 'nt' and conf_file.exists():
        sys.exit('Refusing to overwrite an existing Windows user config.')
    conf_file.write_text(json.dumps(conf))
    env = dict(os.environ, HOME=str(home), CFFIXED_USER_HOME=str(home),
               USER='jellyfin-pip-qa-112', XDG_CACHE_HOME=str(home/'cache'),
               XDG_DATA_HOME=str(home/'data'))
    with (root/'app-launch.log').open('wb') as logs:
        app = subprocess.Popen([str(args.binary.resolve()),'--desktop','--windowed','--terminal'],stdout=logs,stderr=logs,env=env)
        state['pid']=app.pid
        print(f'fixture {url} pid={app.pid}',flush=True)
        for _ in range(90):
            if done.wait(1):
                break
            if app.poll() is not None:
                record({'phase':'PIP_SMOKE_FAIL','error':f'app exited {app.returncode}'})
                break
        else:
            record({'phase':'PIP_SMOKE_FAIL','error':'timeout (check isolated config and app output)'})
        if app.poll() is None:
            app.terminate()
            try:
                app.wait(8)
            except subprocess.TimeoutExpired:
                app.kill()  # only this isolated test instance
sys.exit(0 if state['pass'] else 1)
