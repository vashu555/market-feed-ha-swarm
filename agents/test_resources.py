"""Resource collection contract, capacity warnings and model access; no real model or VM changes."""
import ast
import copy
import json
import time
from pathlib import Path

import pytest
from adk import Agent
from adk.testing import ScriptedModel, call
import labtools

ROOT = Path(__file__).resolve().parents[1]
tree = ast.parse((ROOT / 'scripts/demo/web/panel.py').read_text(encoding='utf-8'))
namespace = {'json': json}
exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n, ast.FunctionDef)
                             and n.name in ('parse_resources', 'parse', 'short_name')], type_ignores=[]),
             'panel-parser', 'exec'), namespace)
parse = namespace['parse']


def readings(cpu='25.0'):
    return [f'resource_cpu\t{cpu}\t2.5\t2\t0.5\t0.4\t0.3\t86400',
            'resource_mem\t1000\t400\t200\t150',
            'resource_disk\text4\t10000\t6000\t3500\t64\t20\t/',
            'resource_disk\txfs\t20000\t18000\t2000\t90\t-\t/data volume',
            f'resource_at\t{time.time()}']


def machine(mid='micro'):
    r = parse(readings())['resources']
    r['disks'] = r['disks'][:1]
    return {'id': mid, 'name': mid + ' VM', 'link': 'live', 'age': 0.5, 'frame': {'resources': r}}


def test_parser_preserves_units_mount_spaces_and_reserved_disk_capacity():
    r = parse(readings())['resources']
    assert r['cpu_percent'] == 25
    assert r['cpu_sample_seconds'] == 2.5
    assert r['cores'] == 2 and r['load'] == [0.5, 0.4, 0.3]
    assert r['memory'] == {'total_bytes': 1024000, 'available_bytes': 409600,
                           'used_bytes': 614400, 'used_percent': 60}
    assert r['swap']['used_percent'] == 25
    assert r['disks'][0]['available_bytes'] == 3500 * 1024
    assert r['disks'][0]['used_percent'] == 64  # df's available-space denominator
    assert r['disks'][1]['mount'] == '/data volume'
    assert r['disks'][1]['inode_percent'] is None


@pytest.mark.parametrize('value', ['', 'nan', 'inf', '-1', '101', 'nonsense'])
def test_bad_cpu_never_becomes_zero(value):
    r = parse(readings(value))['resources']
    assert r.get('cpu_percent') is None
    assert r['memory']['used_percent'] == 60  # other valid fields survive


def test_no_swap_is_distinct_from_unknown_and_bad_rows_do_not_break_frame():
    f = parse(['docker\tactive', 'resource_mem\t1000\t400\t0\t0',
               'resource_disk\text4\t100\t-5\t50\t50\t20\t/', 'resource_at\tnan'])
    assert f['docker'] == 'active'
    assert f['resources']['swap']['total_bytes'] == 0
    assert f['resources']['swap']['used_percent'] is None
    assert not f['resources']['disks']
    assert 'observed_at' not in f['resources']


@pytest.mark.parametrize('mid', ['mumbai', 'hyderabad', 'micro'])
@pytest.mark.parametrize('kind', ['cpu', 'ram', 'disk', 'inodes'])
def test_capacity_warning_at_boundary_on_every_vm(mid, kind):
    m = machine(mid)
    r = m['frame']['resources']
    target, key = {'cpu': (r, 'cpu_percent'), 'ram': (r['memory'], 'used_percent'),
                   'disk': (r['disks'][0], 'used_percent'), 'inodes': (r['disks'][0], 'inode_percent')}[kind]
    target[key] = 84.9
    assert labtools.resource_issues(m) == []
    target[key] = 85
    issues = labtools.check({'machines': [m]})
    assert any(p['key'] == f'resource:{mid}' and p['level'] == 'warn' for p in issues)


@pytest.mark.parametrize('change', ['old_frame', 'old_measurement', 'disconnected', 'missing'])
def test_unavailable_capacity_cannot_look_healthy(change):
    m = machine()
    if change == 'old_frame': m['age'] = 20
    if change == 'old_measurement': m['frame']['resources']['observed_at'] -= 60
    if change == 'disconnected': m['link'] = 'reconnecting'
    if change == 'missing': m['frame'] = None
    assert labtools.resource_issues(m)


def test_tool_has_all_three_vms_timestamps_and_no_fresh_claim_for_stale(monkeypatch):
    ms = [machine(mid) for mid in ('mumbai', 'hyderabad', 'micro')]
    ms[2]['age'] = 50
    monkeypatch.setattr(labtools, 'panel_state', lambda: {'machines': ms})
    out = labtools.vm_resources()
    for mid in ('mumbai', 'hyderabad', 'micro'): assert mid + ' VM' in out
    assert 'IST' in out and 'STALE, not current' in out and 'whole VM' in out
    assert 'mumbai VM' not in labtools.vm_resources('micro')
    assert 'Choose all' in labtools.vm_resources('arbitrary-host')


def test_doctor_can_call_resource_tool(tmp_path, monkeypatch):
    monkeypatch.setattr(labtools, 'panel_state', lambda: {'machines': [machine()]})
    model = ScriptedModel(script=[call('vm_resources', machine='micro'), 'Micro CPU is 25% in this sample.'])
    a = Agent.from_file(ROOT/'agents/lab-doctor.toml', tools=labtools.LAB_TOOLS, model=model, state_dir=tmp_path)
    run = a.run('Show micro VM resources', plan=False)
    assert run.status == 'done', run.stop_reason
    assert 'CPU 25.0%' in str(model.prompts[-1])


def test_capacity_alert_waits_for_fresh_recovery(tmp_path, monkeypatch):
    import watch
    high = machine()
    high['frame']['resources']['memory']['used_percent'] = 90
    stale = copy.deepcopy(high)
    stale['age'] = 30
    low = machine()
    seq = iter([high, high, stale, stale, low, low])
    monkeypatch.setattr(watch, 'current', lambda: [p for p in labtools.check({'machines':[next(seq)]})
                                                if p['key'].startswith('resource:')])
    log = tmp_path/'capacity.log'
    monkeypatch.setattr(watch, 'LOG', log)
    w = watch.Watcher()
    for _ in range(4): w.step()
    assert 'RECOVERED' not in log.read_text()
    w.step(); w.step()
    text = log.read_text()
    assert text.count('ALERT') == 1 and text.count('RECOVERED') == 1
