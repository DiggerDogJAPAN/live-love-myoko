"""Verify one GitHub Actions attempt before the protected alert processor runs."""
from dataclasses import replace
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys

from .changes import PriceChange
from .daily import database_state
from .database import prepare_sync
from .db_connection import connect_database, load_settings
from .duplicate_review import annotate
from .portal_scope import SOURCE_MUNICIPALITIES
from .sources import SOURCES


def successful_steps(jobs, attempt):
    """A failed sibling does not invalidate a completed portal step."""
    run, number = attempt.split(':')
    successes = {}
    for source in SOURCES:
        portal = source in SOURCE_MUNICIPALITIES
        job_name = 'Crawl portals' if portal else 'Crawl ' + source
        step_name = {'suumo': 'Crawl SUUMO', 'rakusumu': 'Crawl Rakusumu'}.get(
            source, 'Run database-backed daily crawler')
        matches = [j for j in jobs if j.get('name') == job_name and str(j.get('run_id')) == run
                   and str(j.get('run_attempt', number)) == number]
        if len(matches) != 1:
            continue
        job = matches[0]
        outcomes = ('success', 'failure') if portal else ('success',)
        if job.get('status') != 'completed' or job.get('conclusion') not in outcomes:
            continue
        steps = [s for s in (job.get('steps') or []) if s.get('name') == step_name]
        if len(steps) != 1 or steps[0].get('status') != 'completed' or steps[0].get('conclusion') != 'success':
            continue
        step = steps[0]
        # GitHub step timestamps are reported to whole seconds.
        try:
            start, end = (datetime.fromisoformat(str(step.get(k)).replace('Z', '+00:00'))
                          for k in ('started_at', 'completed_at'))
        except ValueError:
            continue
        if not start.tzinfo or not end.tzinfo or end < start:
            continue
        successes[source] = (start, end + timedelta(seconds=1))
    return successes


def verified_properties(connection, source, row):
    """Rebuild the same digest, including this observation's price changes."""
    state = database_state(connection, source)
    events = connection.execute("""
        SELECT e.source_key,p.identity_token,e.original_listing_url,
               e.old_price_jpy,e.new_price_jpy,e.detected_at
        FROM crawler.price_changes e JOIN crawler.properties p ON p.id=e.property_id
        WHERE e.source_key=%s AND e.detected_at=%s""", (source, row['observed_at'])).fetchall()
    state = replace(state, price_changes=tuple(PriceChange(**event) for event in events))
    properties, _, checked, digest = prepare_sync(state, source)
    if checked != row['observed_at'] or digest != row['snapshot_sha256']:
        raise ValueError('Snapshot mismatch')
    return properties


def receipts(connection, attempt, steps):
    confirmed = {}
    snapshots = {}
    for row in connection.execute('SELECT * FROM crawler.verified_alert_sources(%s)', (attempt,)).fetchall():
        source = row['source_key']
        if source not in steps:
            continue
        start, end = steps[source]
        if not start <= row['observed_at'] < end:
            continue
        try:
            snapshots[source] = verified_properties(connection, source, row)
        except ValueError:
            continue
        confirmed[source] = {'sha256': row['snapshot_sha256']}

    for source in sorted(steps.keys() - confirmed.keys()):
        print('::warning::No matching complete production snapshot for ' + source)

    # Banks and portals can finish in either order. Repeat the live duplicate
    # review against final committed peers. SQL also requires fresh higher
    # priority feeds for the affected city and retains all existing holds.
    for source, coverage in SOURCE_MUNICIPALITIES.items():
        if source in confirmed:
            current = [p for p in snapshots[source] if p.municipality in coverage]
            others = [p for key, props in snapshots.items() if key != source for p in props]
            confirmed[source]['reviewed'] = [
                p.source_property_id for p in annotate(current, others)
                if p.source_facts['duplicate_review_pending'] == 'false']
    return confirmed


def open_window(connection, attempt, steps):
    """Publish only for the notification step. Expiry covers forced termination."""
    from psycopg.types.json import Jsonb

    with connection.transaction():
        connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        connection.execute("SET LOCAL TIME ZONE 'UTC'")
        verified = receipts(connection, attempt, steps)
        print('Verified sources:', ', '.join(sorted(verified)) or 'none', flush=True)
        if not verified:
            return False
        opened = connection.execute("""
            INSERT INTO crawler.alert_window(singleton,attempt,receipts,expires_at)
            VALUES (true,%s,%s,clock_timestamp()+interval '15 minutes')
            ON CONFLICT (singleton) DO UPDATE SET
              attempt=excluded.attempt,receipts=excluded.receipts,expires_at=excluded.expires_at
            WHERE crawler.alert_window.expires_at<=clock_timestamp()
            RETURNING attempt""", (attempt, Jsonb(verified))).fetchone()
        if not opened:
            raise RuntimeError('An alert window is already active')
    return True


def main(operation):
    attempt = os.environ['GITHUB_RUN_ID'] + ':' + os.environ['GITHUB_RUN_ATTEMPT']
    if operation == 'open':
        jobs = json.loads((Path(os.environ['RUNNER_TEMP']) / 'jobs.json').read_text())['jobs']
        steps = successful_steps(jobs, attempt)
        if not steps:
            print('No successful source steps. Skipping notification processing.')
            return
    with connect_database(load_settings(), application_name='myoko-alert-verifier') as connection:
        if operation == 'close':
            connection.execute("""UPDATE crawler.alert_window SET expires_at=clock_timestamp(),receipts='{}'
                                  WHERE attempt=%s""", (attempt,))
        elif operation == 'open' and open_window(connection, attempt, steps):
            with Path(os.environ['GITHUB_OUTPUT']).open('a') as output:
                print('ready=true', file=output)


if __name__ == '__main__':
    try:
        main(sys.argv[1])
    except Exception as error:
        # Database exceptions can contain row data. Log only the exception class.
        raise SystemExit('Alert verification failed [' + type(error).__name__ + ']') from None
