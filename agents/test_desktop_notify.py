import copy
import json
import pytest
import desktop_notify as desktop


def snapshot(down=None):
    nodes=[{'host':mid,'status':'Down' if mid==down else 'Ready','manager':'Reachable'}
           for mid in ('mumbai','hyderabad','micro')]
    return {'machines':[{'id':mid,'node':mid,'name':mid+' VM','link':'live','age':1,
                         'frame':{'nodes':copy.deepcopy(nodes),'crashed':False}}
                        for mid in ('mumbai','hyderabad','micro')]}


@pytest.mark.parametrize('mid',['mumbai','hyderabad','micro'])
def test_one_notification_per_outage_then_confirmed_recovery(mid,monkeypatch):
    sent=[]
    monkeypatch.setattr(desktop,'notify',lambda *args:sent.append(args))
    w=desktop.VMNotifications()
    w.observe(snapshot(mid)); assert not sent
    w.observe(snapshot()); assert not sent  # transient failure
    w.observe(snapshot(mid)); w.observe(snapshot(mid)); w.observe(snapshot(mid))
    assert len(sent)==1 and mid in sent[0][0] and 'unavailable' in sent[0][0]
    w=desktop.VMNotifications()  # same outage survives watcher restart
    w.observe(snapshot(mid)); w.observe(snapshot(mid)); assert len(sent)==1
    w.observe(None); w.observe(None); assert len(sent)==1
    w.observe(snapshot()); assert len(sent)==1
    w.observe(snapshot()); assert len(sent)==2 and 'recovered' in sent[-1][0]
    w.observe(snapshot()); assert len(sent)==2


def test_connection_loss_is_not_claimed_to_be_powered_off(monkeypatch):
    sent=[]
    monkeypatch.setattr(desktop,'notify',lambda *args:sent.append(args))
    s=snapshot(); s['machines'][0]['link']='reconnecting'
    w=desktop.VMNotifications(); w.observe(s); w.observe(s)
    assert len(sent)==1 and 'network connection may be down' in sent[0][1]


def test_missing_or_unknown_view_never_reports_recovery(monkeypatch):
    sent=[]
    monkeypatch.setattr(desktop,'notify',lambda *args:sent.append(args))
    w=desktop.VMNotifications(); w.observe(snapshot('micro')); w.observe(snapshot('micro'))
    unknown=snapshot()
    for m in unknown['machines']: m['frame']['nodes']=[]
    w.observe(unknown); w.observe(unknown); w.observe({'machines':[]})
    assert len(sent)==1
    w.observe(snapshot()); w.observe(None); w.observe(snapshot()); assert len(sent)==1
    w.observe(snapshot()); assert len(sent)==2


def test_simulated_crash_is_labelled(monkeypatch):
    s=snapshot(); s['machines'][2]['frame']['crashed']=True
    assert desktop.observations(s)['micro'][0] is True
    assert 'simulated' in desktop.observations(s)['micro'][2]


def test_disabled_setting_persists_and_invalid_input_is_rejected():
    assert desktop.enabled()
    desktop.set_enabled(False)
    assert not desktop.enabled()
    assert json.loads(desktop.SETTINGS.read_text())=={'enabled':False}
    with pytest.raises(ValueError): desktop.set_enabled('true')


def test_desktop_text_is_data_not_powershell_source(monkeypatch):
    calls=[]
    monkeypatch.setattr(desktop.subprocess,'run',lambda *args,**kw:calls.append((args,kw)))
    text='$(Get-Secret); `arbitrary` "quoted"'
    desktop.deliver('HA Lab test',text)
    args,kw=calls[0]
    assert text not in ' '.join(args[0])
    assert json.loads(kw['input'])['body']==text
    assert kw['timeout']==25 and '-File' in args[0] and '-Command' not in args[0]


def test_monitor_errors_cannot_stop_watcher(monkeypatch):
    import watch
    monkeypatch.setattr(watch,'panel_state',lambda: (_ for _ in ()).throw(watch.PanelDown('offline')))
    seen=[]
    w=watch.Watcher(); monkeypatch.setattr(w.desktop,'observe',lambda state:seen.append(state))
    # conftest deliberately disables the watcher integration; test its original method from source.
    import ast
    from pathlib import Path
    tree=ast.parse(Path(watch.__file__).read_text())
    cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='Watcher')
    fn=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=='check_desktop')
    ns=vars(watch).copy();exec(compile(ast.Module(body=[fn],type_ignores=[]),'desktop-check','exec'),ns)
    ns['check_desktop'](w)
    assert seen==[None]
