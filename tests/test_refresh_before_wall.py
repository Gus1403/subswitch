"""Preventive renewal exercises the real scheduler, OAuth writer and incidents."""
import json
import io
import os
import subprocess
import threading
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from tests.test_subswitchd_unit import SubswitchdTestCase, Response


class RefreshBeforeWallTests(SubswitchdTestCase):
    NOW = 1788450000.0

    def setUp(self):
        super().setUp()
        self.home = Path(self.tempdir.name) / '.claude'
        self.home.mkdir()
        self.config = {'homes': [str(self.home)], 'enabled': True}
        self.state = self.d.default_state()
        self.d.atomic_write(self.d.CONFIG_PATH, json.dumps({'claude': self.config}))
        self.credentials(5 * 3600)

    def credentials(self, remaining):
        path = self.home / '.credentials.json'
        path.write_text(json.dumps({'claudeAiOauth': {
            'accessToken': 'old-access', 'refreshToken': 'fixture-refresh',
            'expiresAt': (self.NOW + remaining) * 1000}}))
        path.chmod(0o600)

    def request(self, now=None):
        return self.d.request_claude_expiry_refreshes(
            self.config, self.state, self.NOW if now is None else now, self.log)

    def test_a_healthy_five_hours_remaining_is_reserved_before_expiry(self):
        self.assertEqual({'1'}, self.request())
        self.assertEqual('reserved', self.state['claudeKeepaliveRefreshes'][str(self.home)]['status'])

    def execute(self, response=None, error=None):
        self.d.atomic_write(self.d.STATE_PATH, json.dumps(self.state))
        original_run = self.d.run_command
        def child(command, **kwargs):
            if Path(command[0]).name != 'claude-keepalive':
                return original_run(command, **kwargs)
            # Substitute only the subprocess boundary. The actual OAuth
            # implementation, its locks and its credential writer execute.
            code, result = self.d.refresh_claude_oauth(command[-1], self.NOW)
            return code, json.dumps(result), ''
        with patch.object(self.d.urllib.request, 'urlopen',
                          side_effect=error, return_value=Response(response or {
                              'access_token': 'new-access', 'refresh_token': 'new-refresh',
                              'expires_in': 28800})) as http, patch.object(
                                  self.d, 'notify', return_value=True), patch.object(
                                  self.d, 'run_command', side_effect=child):
            self.d.execute_pending_claude_keepalive_refreshes(self.state, self.log, self.NOW)
        return http

    def test_invalid_home_returns_retryable_without_provider_request(self):
        with patch.object(self.d.urllib.request, 'urlopen') as request:
            self.assertEqual((44, {'status': 'retryable'}),
                             self.d.refresh_claude_oauth('invalid\0home', self.NOW))
        request.assert_not_called()

    def test_a_healthy_token_actually_renews_and_persists_rotated_refresh(self):
        self.request()
        http = self.execute()
        self.assertEqual(1, http.call_count)
        request = http.call_args.args[0]
        self.assertEqual('refresh_token', json.loads(request.data)['grant_type'])
        self.assertEqual(self.d.CLAUDE_REFRESH_BETA, request.get_header('Anthropic-beta'))
        self.assertEqual(self.d.CLAUDE_REFRESH_USER_AGENT, request.get_header('User-agent'))
        oauth = json.loads((self.home / '.credentials.json').read_text())['claudeAiOauth']
        self.assertEqual('new-refresh', oauth['refreshToken'])
        self.assertEqual((self.NOW + 28800) * 1000, oauth['expiresAt'])
        self.assertTrue(self.state['claudeKeepaliveRefreshes'][str(self.home)]['refreshVerified'])

    def test_daemon_keepalive_writes_owned_refresh_receipt_with_credential(self):
        """The atomic credential document leaves reconciliation exact provenance."""
        digest = self.d.account_digest('org-refresh', 'owner@example.test')
        self.state['claudeLaneBindings'] = {
            str(self.home): {
                'digest': digest,
                'organizationUuid': 'org-refresh',
                'email': 'owner@example.test',
                'accessTokenDigest': self.d.hashlib.sha256(b'old-access').hexdigest(),
                'accountIdentityChangedAt': self.NOW - 500,
            },
        }
        self.request()
        self.execute()
        document = json.loads((self.home / '.credentials.json').read_text())
        receipt = document['subswitchOwnedRefreshContinuity']
        self.assertEqual(self.d.hashlib.sha256(b'old-access').hexdigest(),
                         receipt['fromAccessTokenDigest'])
        self.assertEqual(self.d.hashlib.sha256(b'new-access').hexdigest(),
                         receipt['toAccessTokenDigest'])
        self.assertEqual(self.NOW - 500, receipt['accountIdentityChangedAt'])
        self.assertNotIn('old-access', json.dumps(receipt))
        self.assertNotIn('new-access', json.dumps(receipt))
        self.assertNotIn('old-refresh', json.dumps(receipt))
        self.assertNotIn('new-refresh', json.dumps(receipt))

    def test_response_control_contention_cannot_expose_old_credential_to_oauth_observer(self):
        """After HTTP, the first holder keeps OAuth through the atomic write."""
        path = self.home / '.credentials.json'
        control_held = threading.Event()
        release_control = threading.Event()
        observer_done = threading.Event()
        observed = []

        def hold_control():
            handle = self.d.acquire_control_lock()
            try:
                control_held.set()
                release_control.wait(2)
            finally:
                self.d.release_control_lock(handle)

        def observe_after_oauth():
            with self.d.oauth_locks((self.home,)):
                observed.append(json.loads(path.read_text())['claudeAiOauth']['accessToken'])
            observer_done.set()

        class ResponseAfterHttp(Response):
            def read(inner):
                contender = threading.Thread(target=hold_control)
                observer = threading.Thread(target=observe_after_oauth)
                contender.start()
                self.assertTrue(control_held.wait(2))
                observer.start()
                # The response has arrived but OAuth remains held by refresh.
                self.assertFalse(observer_done.wait(0.05))
                inner.contender = contender
                inner.observer = observer
                return super().read()

        response = ResponseAfterHttp({
            'access_token': 'new-access', 'refresh_token': 'new-refresh',
            'expires_in': 28800,
        })
        original_write = self.d.atomic_write

        def write_then_release(target, content, mode=0o600):
            original_write(target, content, mode)
            if Path(target) == path:
                release_control.set()

        with patch.object(self.d.urllib.request, 'urlopen', return_value=response), \
                patch.object(self.d, 'atomic_write', side_effect=write_then_release):
            code, result = self.d.refresh_claude_oauth(str(self.home), self.NOW)
        response.contender.join(2)
        response.observer.join(2)
        self.assertEqual((0, 'succeeded'), (code, result['status']))
        self.assertTrue(observer_done.is_set())
        self.assertEqual(['new-access'], observed)

    def test_malformed_token_type_is_unverified_and_tokenish_diagnostics_are_dropped(self):
        with patch.object(self.d.urllib.request, 'urlopen', return_value=Response({
            'access_token': 'new-access', 'expires_in': 28800, 'token_type': ['Bearer'],
        })):
            code, result = self.d.refresh_claude_oauth(str(self.home), self.NOW)
        self.assertEqual((44, 'unverified'), (code, result['status']))
        error = urllib.error.HTTPError(
            self.d.CLAUDE_REFRESH_URL, 403, 'forbidden',
            {'Request-Id': 'fixture-refresh-prefix-which-is-not-an-id'},
            io.BytesIO(json.dumps({'code': 'fixture-refresh-prefix-which-is-not-a-code'}).encode()),
        )
        self.assertEqual({'httpStatus': 403}, self.d._safe_claude_refresh_error_diagnostic(error, {
            'code': 'fixture-refresh-prefix-which-is-not-a-code',
        }))
        for candidate in ({'type': 'invalid_request_error'}, ['invalid_request_error']):
            with self.subTest(candidate=candidate):
                self.assertEqual({'httpStatus': 403}, self.d._safe_claude_refresh_error_diagnostic(
                    error, {'error': candidate},
                ))
                self.assertEqual({}, self.d._sanitize_claude_refresh_diagnostic(
                    {'providerCode': candidate},
                ))

    def test_refresh_403_is_retryable_with_sanitized_provider_diagnostics(self):
        self.request()
        secret = 'fixture-refresh-must-not-escape'
        def error():
            return urllib.error.HTTPError(
                self.d.CLAUDE_REFRESH_URL, 403, 'forbidden',
                {'Request-Id': 'req_refresh_403'},
                io.BytesIO(json.dumps({
                    'error': 'missing_beta_contract',
                    'error_description': 'echoed %s' % secret,
                }).encode()),
            )
        self.execute(error=error())
        record = self.state['claudeKeepaliveRefreshes'][str(self.home)]
        self.assertEqual('failed', record['status'])
        self.assertNotEqual('needs-login', record['status'])
        self.assertEqual({
            'httpStatus': 403, 'requestId': 'req_refresh_403',
            'providerCode': 'missing_beta_contract',
        }, record['diagnostic'])
        # The runner result, including diagnostics, is safe for a future
        # operator-visible log, while response prose is intentionally absent.
        with patch.object(self.d.urllib.request, 'urlopen', side_effect=error()):
            code, result = self.d.refresh_claude_oauth(str(self.home), self.NOW)
        self.assertEqual(44, code)
        self.assertEqual('retryable', result['status'])
        self.assertEqual({
            'httpStatus': 403, 'requestId': 'req_refresh_403',
            'providerCode': 'missing_beta_contract',
        }, result['diagnostic'])
        self.assertNotIn(secret, json.dumps(result))

    def test_refresh_429_without_a_provider_reset_is_retryable_and_honors_retry_after(self):
        retry_at = self.NOW + 1200
        values = ('1200', self.d.email.utils.format_datetime(
            datetime.fromtimestamp(retry_at, timezone.utc), usegmt=True,
        ))
        for retry_after in values:
            with self.subTest(retry_after=retry_after):
                error = urllib.error.HTTPError(
                    self.d.CLAUDE_REFRESH_URL, 429, 'rate limited',
                    {'Retry-After': retry_after},
                    io.BytesIO(json.dumps({'error': 'rate_limited'}).encode()),
                )
                with patch.object(self.d.urllib.request, 'urlopen', side_effect=error):
                    code, result = self.d.refresh_claude_oauth(str(self.home), self.NOW)
                self.assertEqual(44, code)
                self.assertEqual('retryable', result['status'])
                self.assertEqual(429, result['diagnostic']['httpStatus'])
                self.assertEqual(retry_at, result['nextAttemptAt'])
                self.assertEqual(retry_at, self.d._refresh_retry_at(result['nextAttemptAt'], self.NOW))
                self.assertNotEqual('wall-blocked', result['status'])
                self.state = self.d.default_state()
                self.request()
                retry_error = urllib.error.HTTPError(
                    self.d.CLAUDE_REFRESH_URL, 429, 'rate limited',
                    {'Retry-After': retry_after},
                    io.BytesIO(json.dumps({'error': 'rate_limited'}).encode()),
                )
                self.execute(error=retry_error)
                self.assertEqual(
                    retry_at,
                    self.state['claudeKeepaliveRefreshes'][str(self.home)]['nextAttemptAt'],
                )

    def test_machine_shaped_error_fields_cannot_echo_credentials(self):
        error = urllib.error.HTTPError(
            self.d.CLAUDE_REFRESH_URL, 403, 'forbidden',
            {'Request-Id': 'req_fixture-refresh'},
            io.BytesIO(json.dumps({'error': 'invalid_fixture-refresh'}).encode()),
        )
        with patch.object(self.d.urllib.request, 'urlopen', side_effect=error):
            code, result = self.d.refresh_claude_oauth(str(self.home), self.NOW)
        self.assertEqual(44, code)
        self.assertEqual({'httpStatus': 403}, result['diagnostic'])
        self.assertNotIn('fixture-refresh', json.dumps(result))

    def test_successful_refresh_never_overwrites_a_new_identity_generation(self):
        path = self.home / '.credentials.json'

        def concurrent_landing(_request, timeout):
            replacement = {
                'claudeAiOauth': {
                    'accessToken': 'other-access',
                    'refreshToken': 'other-refresh',
                    'expiresAt': (self.NOW + 3600) * 1000,
                },
                'identity': {'email': 'other@example.test'},
            }
            path.write_text(json.dumps(replacement))
            path.chmod(0o600)
            return Response({
                'access_token': 'new-access', 'refresh_token': 'new-refresh',
                'expires_in': 28800,
            })

        with patch.object(self.d.urllib.request, 'urlopen', side_effect=concurrent_landing):
            code, result = self.d.refresh_claude_oauth(str(self.home), self.NOW)
        self.assertEqual(44, code)
        self.assertEqual('conflict', result['status'])
        landed = json.loads(path.read_text())
        self.assertEqual('other@example.test', landed['identity']['email'])
        self.assertEqual('other-refresh', landed['claudeAiOauth']['refreshToken'])

    def wall(self):
        self.state['providers']['claude']['walled'][str(self.home)] = {
            'accountId': '1', 'observedAt': self.NOW - 60,
            'resetAt': self.NOW + 7200, 'reason': 'provider-wall'}

    def test_b_inference_wall_does_not_block_real_oauth_renewal(self):
        self.credentials(3600)
        self.wall()
        self.request()
        self.assertEqual('reserved', self.state['claudeKeepaliveRefreshes'][str(self.home)]['status'])
        http = self.execute()
        self.assertEqual(1, http.call_count)
        self.assertTrue(self.state['claudeKeepaliveRefreshes'][str(self.home)]['refreshVerified'])
        self.assertIn(str(self.home), self.state['providers']['claude']['walled'])

    def test_c_refresh_wall_retries_at_provider_reset(self):
        self.request()
        error = urllib.error.HTTPError(self.d.CLAUDE_REFRESH_URL, 429, 'wall', {},
            io.BytesIO(json.dumps({'resets_at': self.NOW + 1234}).encode()))
        self.execute(error=error)
        record = self.state['claudeKeepaliveRefreshes'][str(self.home)]
        self.assertEqual('wall-blocked', record['status'])
        self.assertEqual(self.NOW + 1234, record['nextAttemptAt'])
        self.assertEqual(set(), self.request(self.NOW + 1233))
        self.request(self.NOW + 1234)
        self.assertEqual('reserved', self.state['claudeKeepaliveRefreshes'][str(self.home)]['status'])
        self.assertEqual(1, self.state['operationalCounters']['claude_refresh_wall_blocked'])
        self.assertEqual(0, self.state['operationalCounters'].get('claude_refresh_needs_login', 0))

    def test_d_real_refresh_401_is_needs_login(self):
        self.request()
        self.execute(error=urllib.error.HTTPError(self.d.CLAUDE_REFRESH_URL, 401, 'unauthorized', {}, io.BytesIO(b'{}')))
        self.assertEqual('needs-login', self.state['claudeKeepaliveRefreshes'][str(self.home)]['status'])
        snapshot = self.d.ProviderSnapshot('claude', '1', (
            self.d.AccountSnapshot('1', tuple(), self.NOW),))
        result = self.d.apply_claude_keepalive_refresh_failures(snapshot, self.config, self.state)
        self.assertEqual('auth-401', result.accounts[0].error)
        self.assertEqual(1, self.state['operationalCounters']['claude_refresh_needs_login'])
        self.assertIn(self.d.incident_id('claude', str(self.home), 'token-refresh-login'), self.state['incidents'])

    def test_e_every_status_releases_same_expiry_after_its_deadline(self):
        for status in ('reserved', 'requested', 'succeeded', 'failed', 'evaluated',
                       'orphaned', 'wall-blocked', 'needs-login', 'corrupt'):
            with self.subTest(status=status):
                self.state = self.d.default_state()
                self.state['claudeKeepaliveRefreshes'] = {str(self.home): {
                    'reason': 'token-expiry', 'expiryWindowAt': self.NOW + 18000,
                    'requestedAt': self.NOW - 1000, 'completedAt': self.NOW - 900,
                    'status': status, 'nextAttemptAt': self.NOW - 1}}
                self.request()
                self.assertEqual('reserved', self.state['claudeKeepaliveRefreshes'][str(self.home)]['status'])

    def test_e_future_or_missing_clocks_fail_open(self):
        for extra in ({}, {'requestedAt': self.NOW + 10**8},
                      {'nextAttemptAt': self.NOW + 10**8}, {'nextAttemptAt': float('nan')}):
            with self.subTest(extra=extra):
                self.state = self.d.default_state()
                self.state['claudeKeepaliveRefreshes'] = {str(self.home): {
                    'reason': 'token-expiry', 'expiryWindowAt': self.NOW + 18000,
                    'status': 'requested', **extra}}
                self.request()
                self.assertEqual('reserved', self.state['claudeKeepaliveRefreshes'][str(self.home)]['status'])

    def test_transport_failure_is_not_auth_401(self):
        self.request()
        self.execute(error=urllib.error.URLError('temporary network outage'))
        snapshot = self.d.ProviderSnapshot('claude', '1', (
            self.d.AccountSnapshot('1', tuple(), self.NOW),))
        self.assertIsNone(self.d.apply_claude_keepalive_refresh_failures(
            snapshot, self.config, self.state).accounts[0].error)

    def store(self):
        self.d._ensure_claude_lane_state(self.state)
        digest = self.d.account_digest('fixture-org', 'stored@example.test')
        self.store_path = self.config_root / 'claude-store' / (digest + '.json')
        self.store_path.parent.mkdir(mode=0o700)
        self.store_path.write_text(json.dumps({
            'schemaVersion': 1, 'digest': digest, 'email': 'stored@example.test',
            'organizationUuid': 'fixture-org',
            'claudeAiOauth': json.loads((self.home / '.credentials.json').read_text())['claudeAiOauth'],
            'exclusiveOwnership': {'state': 'store', 'operationKind': 'handoff',
                'operationId': 'fixture-op', 'sourceHome': str(self.home)}}))
        self.store_path.chmod(0o600)
        self.state['claudeLaneAccounts'][digest] = {
            'digest': digest, 'email': 'stored@example.test',
            'organizationUuid': 'fixture-org', 'location': 'store'}
        self.config.update(lanes=[str(self.home)], laneMode='enforce')
        return digest

    def run_store(self, error=None, now=None):
        moment = self.NOW if now is None else now
        self.d.atomic_write(self.d.STATE_PATH, json.dumps(self.state))
        def child(command, **kwargs):
            code, result = self.d.refresh_claude_oauth(command[-1], moment)
            return code, json.dumps(result), ''
        with patch.object(self.d.urllib.request, 'urlopen', side_effect=error,
                return_value=Response({'access_token': 'stored-new', 'refresh_token': 'stored-refresh-new',
                    'expires_in': 28800})) as http, patch.object(self.d, 'run_command', side_effect=child):
            result = self.d.execute_inactive_claude_store_keepalives(
                {'claude': self.config}, self.state, self.log, moment)
        return result, http

    def test_store_renews_by_expiry_even_when_six_hour_cadence_not_due(self):
        digest = self.store()
        self.state['claudeStoreKeepalives'][digest] = {'at': self.NOW - 600, 'status': 'refreshed'}
        completed, http = self.run_store()
        self.assertEqual([digest], completed)
        self.assertEqual(1, http.call_count)
        self.assertEqual('stored-refresh-new', json.loads(self.store_path.read_text())['claudeAiOauth']['refreshToken'])

    def test_timer_runner_uses_only_configured_homes_in_preventive_mode(self):
        other = Path(self.tempdir.name) / '.claude-unconfigured'
        other.mkdir()
        (other / '.credentials.json').write_text('{}')
        self.d.atomic_write(self.d.CONFIG_PATH, json.dumps({'claude': {
            'homes': [str(self.home)], 'enabled': True,
        }}))
        completed = subprocess.run(
            [str(Path(__file__).parents[1] / 'bin' / 'claude-keepalive')],
            env={
                **os.environ,
                'SUBSWITCH_CONFIG_HOME': str(self.config_root),
                'SUBSWITCH_PREVENTIVE_REFRESH': '1',
                'SUBSWITCH_NETWORK_GUARD': '1',
                'SUBSWITCH_KEEPALIVE_LOG': str(self.config_root / 'timer.log'),
            }, capture_output=True, text=True, check=False,
        )
        self.assertEqual(44, completed.returncode)
        self.assertEqual(['{"status": "retryable"}'], completed.stdout.splitlines())

    def test_preventive_runner_with_missing_credentials_never_invokes_cli(self):
        missing = Path(self.tempdir.name) / '.claude-missing'
        marker = Path(self.tempdir.name) / 'cli-invoked'
        fake_cli = Path(self.tempdir.name) / 'claude'
        fake_cli.write_text('#!/usr/bin/env bash\ntouch "$SUBSWITCH_TEST_CLI_MARKER"\nexit 0\n')
        fake_cli.chmod(0o700)
        completed = subprocess.run(
            [str(Path(__file__).parents[1] / 'bin' / 'claude-keepalive'), str(missing)],
            env={
                **os.environ,
                'SUBSWITCH_PREVENTIVE_REFRESH': '1',
                'SUBSWITCH_NETWORK_GUARD': '1',
                'SUBSWITCH_CLAUDE_BIN': str(fake_cli),
                'SUBSWITCH_TEST_CLI_MARKER': str(marker),
                'SUBSWITCH_KEEPALIVE_LOG': str(self.config_root / 'timer.log'),
            }, capture_output=True, text=True, check=False,
        )
        self.assertEqual(44, completed.returncode)
        self.assertEqual(['{"status":"retryable","reason":"credentials-missing"}'], completed.stdout.splitlines())
        self.assertFalse(marker.exists())

    def test_store_wall_and_401_are_distinct_and_bounded(self):
        digest = self.store()
        completed, _ = self.run_store(error=urllib.error.HTTPError(self.d.CLAUDE_REFRESH_URL, 429,
            'wall', {}, io.BytesIO(json.dumps({'resets_at': self.NOW + 1234}).encode())))
        self.assertEqual([], completed)
        self.assertEqual('wall-blocked', self.state['claudeStoreKeepalives'][digest]['status'])
        self.assertEqual(self.NOW + 1234, self.state['claudeStoreKeepalives'][digest]['nextAttemptAt'])
        completed, http = self.run_store(now=self.NOW + 1233)
        self.assertEqual(0, http.call_count)
        completed, _ = self.run_store(now=self.NOW + 1234, error=urllib.error.HTTPError(
            self.d.CLAUDE_REFRESH_URL, 401, 'unauthorized', {}, io.BytesIO(b'{}')))
        self.assertEqual('needs-login', self.state['claudeStoreKeepalives'][digest]['status'])
        self.assertGreater(self.state['claudeStoreKeepalives'][digest]['nextAttemptAt'], self.NOW + 1234)

    def test_store_quota_wall_still_renews_without_inference(self):
        digest = self.store()
        self.state['claudeLaneAccounts'][digest]['usage'] = {
            'fiveHour': {'pct': 100, 'resetsAt': self.NOW + 600}}
        completed, http = self.run_store()
        self.assertEqual([digest], completed)
        self.assertEqual(1, http.call_count)

    def test_legacy_quota_only_deferral_does_not_delay_renewal(self):
        digest = self.store()
        usage = {'fiveHour': {'pct': 100}}
        self.state['claudeLaneAccounts'][digest]['usage'] = usage
        self.state['claudeStoreKeepalives'][digest] = {
            'at': self.NOW, 'status': 'wall-blocked',
            'wallWindow': json.dumps(usage, sort_keys=True),
            'nextAttemptAt': self.NOW + 10**8}
        completed, http = self.run_store()
        self.assertEqual([digest], completed)
        self.assertEqual(1, http.call_count)

    def test_store_orphaned_running_recovers_after_ttl(self):
        digest = self.store()
        self.state['claudeStoreKeepalives'][digest] = {
            'at': self.NOW - 600, 'status': 'running', 'nextAttemptAt': self.NOW - 1}
        self.assertEqual([digest], self.run_store()[0])

    def test_e_stale_unrelated_journal_degrades_to_private_store_refresh(self):
        digest = self.store()
        journal_path = self.config_root / 'claude-lane-journal.json'
        journal = {'kind': 'keepalive', 'digest': 'a' * 64,
                   'startedAt': self.NOW - 1000, 'updatedAt': self.NOW - 1000,
                   'operationId': 'unrelated-missing-store'}
        journal_path.write_text(json.dumps(journal))
        completed, http = self.run_store()
        self.assertEqual([digest], completed)
        self.assertEqual(1, http.call_count)
        self.assertEqual(journal, json.loads(journal_path.read_text()))
        self.assertFalse((self.config_root / ('claude-keepalive-%s.journal' % digest)).exists())

    def test_e_resetless_inference_wall_does_not_delay_oauth(self):
        digest = self.store()
        self.state['claudeLaneAccounts'][digest]['usage'] = {'fiveHour': {'pct': 100}}
        self.assertEqual([digest], self.run_store()[0])

    def test_oauth_malformed_success_does_not_overwrite_credentials(self):
        before = (self.home / '.credentials.json').read_bytes()
        with patch.object(self.d.urllib.request, 'urlopen', return_value=Response({'access_token': 'new', 'expires_in': 10})):
            code, result = self.d.refresh_claude_oauth(str(self.home), self.NOW)
        self.assertEqual('unverified', result['status'])
        self.assertEqual(before, (self.home / '.credentials.json').read_bytes())

    def test_locked_tick_can_record_risk_without_reentrant_control_lock(self):
        self.wall()
        handle = self.d.acquire_control_lock()
        try:
            with patch.object(self.d.subprocess, 'run', return_value=subprocess.CompletedProcess(
                    ['forge-alert'], 0, '', '')), patch.dict(os.environ, {'SUBSWITCH_ALERT_COMMAND': 'forge-alert'}):
                self.d._reset_alert_budget()
                self.d._refresh_incident(self.state, str(self.home), 'wall-blocked',
                    self.NOW + 3600, self.NOW + 7200, self.NOW, self.log, control_lock=handle)
            self.assertTrue(self.state['incidents'][self.d.incident_id(
                'claude', str(self.home), 'token-refresh-risk')]['openSent'])
        finally:
            self.d.release_control_lock(handle)

    def test_execution_order_uses_expiry_not_home_name(self):
        urgent = Path(self.tempdir.name) / 'zz-urgent'
        urgent.mkdir()
        path = urgent / '.credentials.json'
        path.write_text(json.dumps({'claudeAiOauth': {
            'accessToken': 'urgent', 'refreshToken': 'urgent-refresh',
            'expiresAt': (self.NOW + 60) * 1000}}))
        path.chmod(0o600)
        self.config['homes'].append(str(urgent))
        self.request()
        self.d.atomic_write(self.d.STATE_PATH, json.dumps(self.state, sort_keys=True))
        seen = []
        def child(command, **kwargs):
            seen.append(command[-1])
            return 44, json.dumps({'status': 'retryable'}), ''
        with patch.object(self.d, 'run_command', side_effect=child):
            self.d.execute_pending_claude_keepalive_refreshes(self.state, self.log, self.NOW)
        self.assertEqual([str(urgent), str(self.home)], seen)
