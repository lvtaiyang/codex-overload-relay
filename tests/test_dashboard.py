import importlib.util
from datetime import datetime, timedelta
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('dashboard', ROOT / 'dashboard/server.py')
dashboard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dashboard)
spec = importlib.util.spec_from_file_location('analyze_log', ROOT / 'tools/analyze_log.py')
analyze_log = importlib.util.module_from_spec(spec)
spec.loader.exec_module(analyze_log)


class DashboardTests(unittest.TestCase):
    def test_statistics_do_not_expose_log_text_or_count_forwarding_as_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'relay.log'
            path.write_text('\n'.join([
                '2026-11-04 12:00:01 [10] POST /responses (123B) | SECRET_PRIVATE_CONTENT',
                '2026-11-04 12:00:02 [10] attempt 1: retryable (SECRET_PRIVATE_CONTENT)',
                '2026-11-04 12:00:03 [10] attempt 2: ok, streaming',
                '2026-11-04 12:00:04 evt#1 SECRET_PRIVATE_CONTENT',
                '2026-11-04 12:00:05 [11] attempt 1: upstream 401, passthrough',
                '2026-11-04 12:00:06 [12] giving up after 3 attempts',
                '2026-11-04 12:00:06 [15] retry delay 8s exceeds remaining budget; giving up after 1 attempts',
                '2026-11-04 12:00:07 [13] abandoning retries after 1 attempts (client gone)',
                '2026-11-03 12:00:00 [14] POST /responses (8B)',
            ]), encoding='utf8')
            result = dashboard.metrics(path, now=datetime(2026, 11, 4, 12, 10))
            self.assertEqual(result['counts'], dict(requests=1, retries=1, started=1, exhausted=2, cancelled=1, http_errors=1))
            self.assertNotIn('SECRET_PRIVATE_CONTENT', json.dumps(result))
            self.assertNotIn('successful', result['counts'])
            self.assertFalse(dashboard.metrics(Path(tmp) / 'missing')['available'])

    def test_sizes_and_stream_outcomes_are_numeric_and_preserve_privacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'relay.log'
            messages = [
                '[10] POST /responses (511195B) | tools=299492B/23 PRIVATE',
                '[10] prelude_cap_hit limit=1048576B; committing without replay',
                '[10] stream ended: eof; terminal=response.failed; forwarded=9B; code=server_is_overloaded;',
                '[11] stream ended: eof; terminal=none; forwarded=4B;',
                '[12] stream ended: eof; terminal=response.completed; forwarded=3B;',
                '[13] attempt 1: upstream 504, passthrough (upstream idle timeout)',
            ]
            path.write_text('\n'.join('2026-11-30 12:00:00 ' + m for m in messages), encoding='utf8')
            result = dashboard.metrics(path, now=datetime(2026, 11, 30, 12, 1))
            self.assertEqual(result['sizes'], dict(request_bytes_max=511195, tools_bytes_max=299492))
            self.assertEqual(result['streams'], dict(completed=1, failed=1, interrupted=1, prelude_cap_hit=1))
            self.assertEqual(result['counts']['http_errors'], 1)
            self.assertNotIn('PRIVATE', json.dumps(result))

    def test_foreign_origin_and_host_rejected_and_raw_log_route_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = dashboard.Server(('127.0.0.1', 0), dashboard.Handler)
            server.log_path, server.minutes = Path(tmp) / 'missing', 60
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            def get(path, headers=None):
                client = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                try:
                    client.request('GET', path, headers=headers or {})
                    response = client.getresponse()
                    return response.status, dict(response.getheaders()), response.read()
                finally:
                    client.close()
            try:
                status, headers, body = get('/api/metrics')
                self.assertEqual(status, 200)
                self.assertNotIn('Access-Control-Allow-Origin', headers)
                self.assertFalse(json.loads(body)['available'])
                self.assertEqual(get('/api/metrics', {'Origin': 'https://foreign.example'})[0], 403)
                self.assertEqual(get('/api/metrics', {'Host': 'foreign.example'})[0], 403)
                self.assertEqual(get('/relay.log')[0], 404)
                self.assertEqual(get('/')[0], 200)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(2)

    def test_recovery_assessment_states_and_cli_parity(self):
        now = datetime(2026, 12, 16, 12, 0, 0)
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Missing log -> unavailable
            missing = Path(tmp) / 'missing.log'
            self.assertEqual(dashboard.metrics(missing, now=now)['recovery']['status'], 'unavailable')

            # 2. Recent overload -> active_protection
            active = Path(tmp) / 'active.log'
            active.write_text('\n'.join([
                '2026-12-16 11:00:00 [100] POST /responses (1000B) | PRIVATE',
                '2026-12-16 11:00:10 [100] attempt 1: retryable (overload) retry_after=320s (capped=2s)',
                '2026-12-16 11:00:22 [100] attempt 2: ok, streaming',
            ]), encoding='utf8')
            res = dashboard.metrics(active, now=now)
            self.assertEqual(res['recovery']['status'], 'active_protection')
            self.assertEqual(res['recovery']['recent_24h_overloads'], 1)
            self.assertNotIn('PRIVATE', json.dumps(res))
            self.assertEqual(analyze_log.assess_recovery(active, now=now)['status'], 'active_protection')

            # 3. Short burst of 40 clean requests over 2h -> observing (span < 24h)
            burst = Path(tmp) / 'burst.log'
            burst_lines = []
            for i in range(40):
                ts = (now - timedelta(minutes=120 - i * 2)).strftime('%Y-%m-%d %H:%M:%S')
                burst_lines.append(f'{ts} [{200 + i}] POST /responses (1000B)')
                burst_lines.append(f'{ts} [{200 + i}] attempt 1: ok, streaming')
            burst.write_text('\n'.join(burst_lines), encoding='utf8')
            rec_burst = dashboard.metrics(burst, now=now)['recovery']
            self.assertEqual(rec_burst['status'], 'observing')
            self.assertEqual(rec_burst['clean_requests'], 40)
            self.assertLess(rec_burst['clean_span_hours'], 24.0)
            self.assertEqual(analyze_log.assess_recovery(burst, now=now)['status'], 'observing')

            # 4. Old outage 40h ago followed by 32 clean requests across 26h -> likely_recovered
            recovered = Path(tmp) / 'recovered.log'
            rec_lines = [
                '2026-12-14 20:00:00 [99] POST /responses (1000B)',
                '2026-12-14 20:00:10 [99] attempt 1: retryable (overload) retry_after=350s',
            ]
            for i in range(32):
                ts = (now - timedelta(hours=26) + timedelta(minutes=i * 50)).strftime('%Y-%m-%d %H:%M:%S')
                rec_lines.append(f'{ts} [{300 + i}] POST /responses (2000B)')
                rec_lines.append(f'{ts} [{300 + i}] attempt 1: ok, streaming')
            recovered.write_text('\n'.join(rec_lines), encoding='utf8')
            rec_ok = dashboard.metrics(recovered, now=now)['recovery']
            self.assertEqual(rec_ok['status'], 'likely_recovered')
            self.assertEqual(rec_ok['clean_requests'], 32)
            self.assertGreaterEqual(rec_ok['clean_span_hours'], 24.0)
            self.assertEqual(rec_ok['recent_24h_overloads'], 0)
            self.assertEqual(rec_ok['first_try_rate'], 100.0)
            self.assertEqual(analyze_log.assess_recovery(recovered, now=now)['status'], 'likely_recovered')
