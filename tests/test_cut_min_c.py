"""Cut-turn delivery through real authorization on a private, realistically wrapped editor."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from tmux_conformance import PrivateTmuxServer, tmux_available
import subswitchd as d

UUID = '123e4567-dfbd-4195-8a1e-f6dfe6712d74'
FAKE = r'''#!/usr/bin/env python3
import os,sys,tty,json,time,textwrap
path,uid,mode,control=sys.argv[1:5]
tty.setraw(0)
draft=''
def draw():
    width=os.get_terminal_size().columns
    rows=textwrap.wrap(draft,width=width-2,replace_whitespace=False,drop_whitespace=True) or ['']
    status=open(control).read()
    body='\r\n'.join(('❯ ' if i==0 else '  ')+row for i,row in enumerate(rows))
    sys.stdout.write('\x1b[H'+''.join('\x1b[2K\x1b[1B' for _ in range(23))+'\x1b[2K\x1b[H')
    print(('─'*width)+'\r\n'+body+'\r\n'+('─'*width)+'\r\n  Opus 5.5 | ctx: 2k/100k (2%)\r\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\r\n'+status,end='',flush=True)
draw()
while True:
    for char in os.read(0,4096).decode():
        if char=='\x0c':
            continue
        if char not in '\r\n':
            draft+=char
            continue
        if draft:
            stamp=lambda: time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())
            with open(path,'a') as out:
                out.write(json.dumps(dict(type='user',sessionId=uid,timestamp=stamp(),message=dict(role='user',content=draft)))+'\n')
                if mode=='progress':
                    out.write(json.dumps(dict(type='assistant',sessionId=uid,timestamp=stamp(),message=dict(role='assistant',model='claude-opus-5-5',id='msg_fixture',content=[dict(type='text',text='Fixture completed.')])) )+'\n')
            draft=''
    draw()
'''

@unittest.skipUnless(tmux_available(), 'tmux required')
class CutTurn(unittest.TestCase):
    def test_progress(self): self.replay('progress')
    def test_no_progress(self): self.replay('none')
    def test_busy_then_free(self): self.replay('busy')
    def test_newer_user(self): self.replay('user')
    def test_restart_between_text_and_enter(self): self.replay('restart')
    def test_lifecycle_customer(self): self.replay('customer')

    def test_host_sized_process_scan(self):
        # Live 2026-11-22: a full process scan inside the final authorization
        # window expired every send, silently; a fake inventory is instant.
        self.replay('slow-scan')

    def test_guards(self):
        for case in ('historical','expired','same-process','missing-read','draft','dialog','other-holder'):
            self.replay(case)

    def replay(self, case):
        for width in (80,164,199):
            with self.subTest(width=width), tempfile.TemporaryDirectory() as tmp, PrivateTmuxServer() as server:
                root=Path(tmp); home=root/'home'; path=home/'projects'/'fixture'/(UUID+'.jsonl')
                path.parent.mkdir(parents=True); control=root/'control'; control.write_text('')
                cut=time.time()-10
                path.write_text(json.dumps(dict(type='assistant',sessionId=UUID,timestamp=d.utc_stamp(cut),isApiErrorMessage=True,message=dict(role='assistant',model='<synthetic>',content=[dict(type='text',text="You've hit your weekly limit · resets Nov 28, 12pm (Europe/Berlin)\n/usage-credits to finish what you're working on.")])) )+'\n')
                source=root/'source'; source.mkdir()
                source_path=source/(UUID+'.jsonl'); source_path.write_text(path.read_text())
                script=root/'claude'; script.write_text(FAKE); script.chmod(0o700)
                args=[str(script),str(path),UUID,'progress' if case=='progress' else 'none',str(control),'--resume',UUID]
                source_result=server.run('new-session','-d','-s','cut-source','-x',str(width),'-y','24',str(script),str(source_path),UUID,'none',str(control),'--resume',UUID)
                self.assertEqual(0,source_result.returncode,source_result.stderr)
                server.run('kill-session','-t','=cut-source')
                path.write_text(source_path.read_text())
                result=server.run('new-session','-d','-s','fixture','-x',str(width),'-y','24',*args)
                self.assertEqual(0,result.returncode,result.stderr); time.sleep(.15)
                pane,pid=server.run('list-panes','-F','#{pane_id}\t#{pane_pid}').stdout.decode().strip().split('\t')
                entry=dict(pane=pane,pid=pid,agentPid=pid,agentStartedAt=1.,agentStartEpoch=cut+1,sessionId=UUID,home=str(home),jsonlPath=str(path),session='customer-a' if case=='customer' else 'fixture')
                inventory={pid:dict(argv=args,environment=['CLAUDE_CONFIG_DIR='+str(home)],parent='1',start_time=1.)}
                config=dict(enforce=True,watcher=dict(resumeMode='enforce'),claude=dict(homes=[str(home)]))
                snapshot=d.ProviderSnapshot('claude','1',(d.AccountSnapshot('1',(d.Window('fivehour',20,d.WindowKind.FIVE_HOUR,cut+3600),d.Window('sevenday',20,d.WindowKind.WEEKLY,cut+86400)),observed_at=cut+2),))
                state=d.default_state(); state['claudeCutTurnInstalledAt']=cut-1
                blocked=case in ('user','historical','expired','same-process','missing-read','draft','dialog','other-holder')
                if case=='historical': state['claudeCutTurnInstalledAt']=cut+1
                if case=='expired':
                    path.write_text(path.read_text().replace(d.utc_stamp(cut),d.utc_stamp(cut-7*3600)))
                    state['claudeCutTurnInstalledAt']=cut-8*3600
                if case=='same-process': entry['agentStartEpoch']=cut-2
                if case=='missing-read': snapshot=None
                if case=='other-holder': inventory['99999999']=dict(inventory[pid])
                if case=='draft': server.run('send-keys','-t',pane,'-l','Fixture draft'); time.sleep(.08)
                if case=='dialog':
                    control.write_text('What do you want to do?\nEnter to confirm'); server.run('send-keys','-t',pane,'C-l'); time.sleep(.08)
                sent=[]; interrupted=[False]; log=Mock(); state_path=root/'state.json'
                original=d.run_command
                def route(argv,*a,**kw):
                    if argv[0]!='tmux': return original(argv,*a,**kw)
                    if 'send-keys' in argv:
                        persisted=json.loads(state_path.read_text())
                        self.assertEqual(1,len(persisted['claudeCutTurnEpisodes']))
                        sent.append(argv)
                    result=server.run(*argv[1:])
                    if 'send-keys' in argv and '-l' in argv:
                        time.sleep(.08)
                        if case=='restart' and not interrupted[0]:
                            interrupted[0]=True
                            raise RuntimeError('simulated daemon death after typing')
                    return result.returncode,result.stdout.decode(),result.stderr.decode()
                def scan():
                    if case=='slow-scan' and sys._getframe(1).f_code.co_name=='_live_claude_processes_with_uuid':
                        time.sleep(d.ACTION_FINAL_WINDOW_SECONDS+.1)
                    return inventory
                def tick():
                    entry['screenCapture']=server.run('capture-pane','-p','-t',pane).stdout.decode()
                    d.update_session_stuck_truth(state,[entry])
                    d.reconcile_claude_cut_turns(config,state,[entry],snapshot,time.time(),log,scan)
                with patch.object(d,'STATE_PATH',state_path), patch.object(d,'run_command',side_effect=route), patch.object(d,'acquire_control_lock',return_value=None), patch.object(d,'_lifecycle_owns_session',return_value=case=='customer'):
                    if case=='customer': self.assertTrue(d._lifecycle_owns_session(entry['session']))
                    if case=='busy':
                        control.write_text('✻ Working…'); server.run('send-keys','-t',pane,'C-l'); time.sleep(.08)
                        tick(); self.assertEqual([],sent)
                        control.write_text(''); server.run('send-keys','-t',pane,'C-l'); time.sleep(.08)
                    if case=='user':
                        with path.open('a') as out: out.write(json.dumps(dict(type='user',sessionId=UUID,timestamp=d.utc_stamp(time.time()),message=dict(role='user',content='New fixture instruction')))+'\n')
                    if case=='restart':
                        with self.assertRaisesRegex(RuntimeError,'simulated'): tick()
                        state=d.merge_state(json.loads(state_path.read_text()))
                    for _ in range(3): tick(); time.sleep(.08)
                self.assertEqual(0 if blocked else 2,len(sent),(sent,log.mock_calls,server.run('capture-pane','-p','-t',pane).stdout.decode()))
                rows=[json.loads(x) for x in path.read_text().splitlines()]
                submitted=[r for r in rows if r['type']=='user']
                self.assertEqual(1 if case=='user' or not blocked else 0,len(submitted))
                if not blocked:
                    text=submitted[0]['message']['content']; self.assertLess(len(text),200)
                    self.assertIn('inspect completed actions',text); self.assertIn('verify the recipient',text.lower())
                    logs=' '.join(str(x) for x in log.mock_calls)
                    self.assertEqual(case=='progress','cut turn progress' in logs)
                print('private-tmux case=%s width=%d text=%d enter=%d' % (case,width,sum('-l' in a for a in sent),sum('-l' not in a for a in sent)))
