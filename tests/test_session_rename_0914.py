from tests.test_subswitchd_unit import SubswitchdTestCase

class SessionRenameReceiptTests(SubswitchdTestCase):
    def test_display_name_change_preserves_stable_process_and_pane_identity(self):
        d=self.daemon
        uuid='123e4567-0e10-4158-85bc-fed3813765b7'
        domain='linux:test-host:pid:[4026531836]'
        row={'start_time':96312218.0,'pidDomain':domain,
             'sessionRecordHome':'/claude', 'sessionRecord':{
                 'pid':3423177,'procStart':'96312218','pidDomain':domain,
                 'kind':'interactive','sessionId':uuid,
                 'tmux':'shell-135145:@626.%1225'}}
        hit={'session':'inbox-ui-ux','windowId':'@626','pane':'%1225'}
        self.assertEqual(('session-record',uuid),d._claude_session_record_uuid(
            '3423177',row,'/claude',hit))
        for changed in ({'windowId':'@627'},{'pane':'%1226'}):
            self.assertEqual(('invalid-session-record',None),d._claude_session_record_uuid(
                '3423177',row,'/claude',{**hit,**changed}))
        reused={**row,'start_time':96312219.0}
        self.assertEqual(('invalid-session-record',None),d._claude_session_record_uuid(
            '3423177',reused,'/claude',hit))
