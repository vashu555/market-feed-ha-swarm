"""Local Windows desktop notifications. No model, browser permission, or external service."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SETTINGS = HERE / '.state' / 'desktop-notifications.json'
OUTAGES = HERE / '.state' / 'desktop-outages.json'
DELIVERY_LOG = HERE / '.state' / 'desktop-delivery.log'
POWERSHELL = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
PENDING = queue.Queue(maxsize=16)
LOCK = threading.Lock()
worker = None


def supported():
    return os.name == 'nt' and POWERSHELL.is_file()


def enabled():
    try:
        return json.loads(SETTINGS.read_text(encoding='utf-8')).get('enabled') is True
    except (OSError, ValueError, AttributeError):
        return True


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data), encoding='utf-8')
    temp.replace(path)


def status():
    return {'supported': supported(), 'enabled': enabled()}


def set_enabled(value):
    if type(value) is not bool:
        raise ValueError('enabled must be true or false')
    with LOCK:
        save_json(SETTINGS, {'enabled': value})
    return status()


def delivery_log(message):
    try:
        DELIVERY_LOG.parent.mkdir(parents=True, exist_ok=True)
        with DELIVERY_LOG.open('a', encoding='utf-8') as f:
            f.write(time.strftime('%Y-%m-%d %H:%M:%S %z') + ' ' + message + '\n')
    except OSError:
        pass


def deliver(title, body):
    # Text travels as JSON on stdin, never as PowerShell source or command-line interpolation.
    subprocess.run([str(POWERSHELL), '-NoProfile', '-NonInteractive', '-STA', '-WindowStyle', 'Hidden',
                    '-File', str(HERE / 'desktop-notify.ps1')],
                   input=json.dumps({'title': title[:63], 'body': body[:240]}).encode('ascii'),
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=25, check=True,
                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def consume():
    while True:
        title, body = PENDING.get()
        try:
            if enabled():
                deliver(title, body)
                delivery_log('SUBMITTED ' + title)
        except (OSError, subprocess.SubprocessError) as e:
            delivery_log('FAILED ' + title + ': ' + type(e).__name__)
        finally:
            PENDING.task_done()


def notify(title, body):
    global worker
    if not supported() or not enabled():
        return False
    with LOCK:
        if worker is None or not worker.is_alive():
            worker = threading.Thread(target=consume, daemon=True)
            worker.start()
    try:
        PENDING.put_nowait((title, body))
        return True
    except queue.Full:
        delivery_log('DROPPED notification: delivery queue full')
        return False


def observations(state):
    """Per-VM down/up/unknown. SSH loss is unreachable, not proof of a powered-off VM."""
    machines = state.get('machines', [])
    def fresh(m):
        return m.get('link') == 'live' and m.get('age') is not None and m['age'] <= 15 and bool(m.get('frame'))
    views = sorted((m for m in machines if fresh(m) and m['frame'].get('nodes')), key=lambda m:m['age'])
    nodes = {n['host']: n for n in views[0]['frame']['nodes']} if views else {}
    out = {}
    for m in machines:
        mid, name = m.get('id'), m.get('name', 'VM')
        if mid not in ('mumbai', 'hyderabad', 'micro'):
            continue
        n = nodes.get(m.get('node'))
        if fresh(m) and m['frame'].get('crashed'):
            out[mid] = (True, name, 'A simulated lab crash is active; the VM is isolated from the cluster.')
        elif n and (n.get('status') != 'Ready' or n.get('manager') == 'Unreachable'):
            out[mid] = (True, name, 'Swarm reports this VM unavailable. Check the HA lab control panel.')
        elif not fresh(m):
            out[mid] = (True, name, 'This PC cannot get fresh readings. The VM or its network connection may be down.')
        elif n and n.get('status') == 'Ready':
            out[mid] = (False, name, 'Fresh VM readings are back and Swarm reports the node ready.')
        else:
            out[mid] = (None, name, 'Cluster state is not confirmed yet.')
    return out


class VMNotifications:
    def __init__(self):
        self.streaks = {}
        try:
            active = json.loads(OUTAGES.read_text(encoding='utf-8'))
            self.active = {k:v for k,v in active.items() if k in ('mumbai','hyderabad','micro') and isinstance(v,str)}
        except (OSError, ValueError, AttributeError):
            self.active = {}

    def observe(self, state):
        if state is None:
            self.streaks.clear()  # An unreadable panel cannot establish a failure or recovery.
            return
        samples = observations(state)
        for mid in list(self.streaks):
            if mid not in samples:
                self.streaks.pop(mid)
        for mid, (down, name, why) in samples.items():
            if down is None:
                self.streaks.pop(mid, None)
                continue
            previous, count = self.streaks.get(mid, (None, 0))
            count = count + 1 if previous == down else 1
            self.streaks[mid] = (down, count)
            if count < 2 or down == (mid in self.active):
                continue
            if down:
                self.active[mid] = name
                title = f'HA Lab: {name} unavailable'
            else:
                self.active.pop(mid, None)
                title = f'HA Lab: {name} recovered'
            # Save outage identity across watcher restarts; repeated failures do not spam the desktop.
            try:
                save_json(OUTAGES, self.active)
            except OSError as e:
                delivery_log('STATE SAVE FAILED: ' + type(e).__name__)
            notify(title, why)
