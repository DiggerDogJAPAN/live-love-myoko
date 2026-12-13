"""Offline Actions and crawler snapshot checks. Never invoke an email provider."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from unittest import TestCase
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from myoko_property_crawler.alert_sources import (
    main, open_window, receipts, successful_steps, verified_properties,
)
from myoko_property_crawler.changes import State
from myoko_property_crawler.database import prepare_sync
from myoko_property_crawler.sources import SOURCES
from .helpers import DAY_ONE
from .test_database_sync import prop

BANK = 'myoko_akiya_bank'
ATTEMPT = '123:2'


def jobs(**outcomes):
    def step(name, source):
        return dict(name=name, status='completed', conclusion=outcomes.get(source, 'success'),
                    started_at='2026-10-27T00:00:00Z', completed_at='2026-10-27T00:00:42Z')

    def job(name, steps):
        result = 'success' if all(s['conclusion'] == 'success' for s in steps) else 'failure'
        return dict(run_id=123, run_attempt=2, name='Crawl ' + name, status='completed',
                    conclusion=result, steps=steps)

    banks = [job(s, [step('Run database-backed daily crawler', s)]) for s in SOURCES if s.endswith('_bank')]
    return banks + [job('portals', [step('Crawl SUUMO', 'suumo'), step('Crawl Rakusumu', 'rakusumu')])]


def row(source):
    return dict(source_key=source, observed_at=DAY_ONE, snapshot_sha256='a' * 64)


class AlertSourceTests(TestCase):
    def test_each_step_is_independent_even_in_a_failed_portal_job(self):
        for failed in (set(), {BANK}, {'suumo'}, {'rakusumu'}, {BANK, 'rakusumu'}, set(SOURCES)):
            with self.subTest(failed=failed):
                results = jobs(**{key: 'failure' for key in failed})
                self.assertEqual(set(successful_steps(results, ATTEMPT)), set(SOURCES) - failed)

    def test_cancelled_skipped_ambiguous_and_wrong_attempt_steps_are_excluded(self):
        results = jobs(suumo='skipped', rakusumu='cancelled')
        results[0]['conclusion'] = 'cancelled'
        results[1]['steps'][0]['status'] = 'in_progress'
        results[2]['run_attempt'] = 1
        results.append(results[3])
        self.assertFalse(successful_steps(results, ATTEMPT))
        self.assertFalse(successful_steps(jobs(), '124:2'))
        self.assertFalse(successful_steps(jobs(), '123:1'))

    def test_missing_step_times_do_not_block_other_sources(self):
        results = jobs()
        results[-1]['steps'][1]['completed_at'] = None
        self.assertEqual(set(successful_steps(results, ATTEMPT)), set(SOURCES) - {'rakusumu'})

    @patch('myoko_property_crawler.alert_sources.database_state')
    def test_snapshot_digest_rejects_changed_inventory(self, database_state):
        state = State((prop(),), (), {BANK: DAY_ONE})
        database_state.return_value = state
        record = dict(row(BANK), snapshot_sha256=prepare_sync(state)[3])
        connection = MagicMock()
        connection.execute.return_value.fetchall.return_value = []
        self.assertEqual(len(verified_properties(connection, BANK, record)), 1)
        database_state.return_value = replace(state, properties=(replace(prop(), asking_price_jpy=123),))
        with self.assertRaisesRegex(ValueError, 'Snapshot mismatch'):
            verified_properties(connection, BANK, record)

    @patch('myoko_property_crawler.alert_sources.verified_properties')
    def test_stale_and_corrupt_sources_cannot_authorize_or_block_healthy_bank(self, verify):
        connection = MagicMock()
        connection.execute.return_value.fetchall.return_value = [
            dict(row('suumo'), observed_at=DAY_ONE-timedelta(seconds=1)), row('iizuna_akiya_bank'),
            row(BANK), row('rakusumu')]
        verify.side_effect = [ValueError('invalid'), [prop()]]
        result = receipts(connection, ATTEMPT, successful_steps(jobs(rakusumu='failure'), ATTEMPT))
        self.assertEqual(set(result), {BANK})
        self.assertEqual(verify.call_count, 2)

    @patch('myoko_property_crawler.alert_sources.verified_properties')
    def test_final_duplicate_review_catches_bank_committed_after_portal(self, verify):
        base = replace(prop(), municipality='Myoko', address='新潟県妙高市月岡2-1',
                       building_area_sqm=Decimal(120), land_area_sqm=Decimal(240))
        duplicate = replace(base, source_key='suumo', source_property_id='90000001')
        other = replace(duplicate, source_property_id='90000002', land_area_sqm=Decimal(310))
        connection = MagicMock()
        connection.execute.return_value.fetchall.return_value = [row('suumo'), row(BANK)]
        verify.side_effect = [[duplicate, other], [base]]
        result = receipts(connection, ATTEMPT, successful_steps(jobs(), ATTEMPT))
        self.assertEqual(result['suumo']['reviewed'], ['90000002'])

    def test_no_verified_source_never_calls_processor(self):
        connection = MagicMock()
        connection.execute.return_value.fetchall.return_value = []
        self.assertFalse(open_window(connection, ATTEMPT, successful_steps(jobs(), ATTEMPT)))
        self.assertNotIn('INSERT', str(connection.execute.call_args_list))

    @patch('myoko_property_crawler.alert_sources.receipts')
    @patch('myoko_property_crawler.alert_sources.load_settings')
    @patch('myoko_property_crawler.alert_sources.connect_database')
    def test_only_committed_window_enables_processing_and_closes_by_attempt(self, connect, settings, verified):
        verified.return_value = {BANK: {'sha256': 'a' * 64}}
        connection = connect.return_value.__enter__.return_value
        with TemporaryDirectory() as temp, patch.dict(os.environ, GITHUB_RUN_ID='123',
                GITHUB_RUN_ATTEMPT='2', RUNNER_TEMP=temp, GITHUB_OUTPUT=temp+'/result'):
            path = Path(temp)/'jobs.json'
            output = Path(temp)/'result'
            path.write_text(json.dumps({'jobs': jobs(**{key:'failure' for key in SOURCES})}))
            main('open')
            connect.assert_not_called()
            self.assertFalse(output.exists())
            path.write_text(json.dumps({'jobs': jobs(rakusumu='failure')}))
            main('open')
            self.assertEqual(output.read_text(), 'ready=true\n')
            self.assertIn('INSERT INTO crawler.alert_window', connection.execute.call_args.args[0])
            main('close')
        last = connection.execute.call_args.args
        self.assertIn('UPDATE crawler.alert_window', last[0])
        self.assertEqual(last[1], (ATTEMPT,))
