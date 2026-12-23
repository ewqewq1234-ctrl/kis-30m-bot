"""Offline tests for durable dividend checkpoint publication."""
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from dividend_value.checkpoint import (
    GitPublisher,
    continuation_decision,
    merge_checkpoints,
    validate_checkpoint,
)


def git(*args, cwd=None):
    return subprocess.run(['git', *args], cwd=cwd, check=True, text=True,
                          capture_output=True).stdout.strip()


class GitPublisherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.remote = self.root / 'remote.git'
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        git('init', '--bare', str(self.remote))
        git('init', '-b', 'main', cwd=self.workspace)
        git('remote', 'add', 'origin', str(self.remote), cwd=self.workspace)
        git('config', 'user.name', 'test', cwd=self.workspace)
        git('config', 'user.email', 'test@example.invalid', cwd=self.workspace)
        (self.workspace / 'README').write_text('fixture\n')
        git('add', 'README', cwd=self.workspace)
        git('commit', '-m', 'fixture', cwd=self.workspace)
        git('push', '-u', 'origin', 'main', cwd=self.workspace)
        self.publisher = GitPublisher(self.workspace, attempts=3, backoff=0,
                                      sleep=lambda _: None)
        self.source = self.root / 'source'
        self.source.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def checkpoint(self, session='session-a', as_of='2026-12-18', codes=('000001',),
                   created_at='2026-12-18T00:00:00+00:00'):
        rows = [{'code': code, 'status': 'PASS', 'query_complete': True,
                 'checkpoint_processed_at': created_at} for code in codes]
        return {
            'schema_version': 1,
            'session_id': session,
            'as_of': as_of,
            'universe_fingerprint': 'fingerprint-' + session,
            'universe_total': 3,
            'eligible_total': 3,
            'created_at': created_at,
            'updated_at': created_at,
            'continuation_count': 0,
            'processed_symbols': len(codes),
            'remaining_symbols': 3 - len(codes),
            'completed_symbols': list(codes),
            'failed_symbols': [],
            'completion_status': 'INCOMPLETE',
            'metadata': {'consecutive_no_progress_batches': 0},
            'rows': rows,
        }

    def write_partial(self, checkpoint, directory=None):
        directory = directory or self.source
        directory.mkdir(parents=True, exist_ok=True)
        snapshot = {
            'partial': True,
            'publication_status': 'PARTIAL_CHECKPOINT',
            'screening_session_id': checkpoint['session_id'],
            'as_of': checkpoint['as_of'],
            'universe_verified': True,
            'universe_total': checkpoint['universe_total'],
            'processed_total': checkpoint['processed_symbols'],
            'unprocessed': checkpoint['remaining_symbols'],
            'query_failed': 0,
            'counts': {'PASS': checkpoint['processed_symbols'], 'FAIL': 0,
                       'REVIEW': 0, 'EXCLUDED': 0},
            'candidates': checkpoint['rows'],
        }
        (directory / 'screening-checkpoint.json').write_text(json.dumps(checkpoint))
        (directory / 'partial-signals.json').write_text(json.dumps(snapshot))
        return {
            'screening-checkpoint.json': directory / 'screening-checkpoint.json',
            'partial-signals.json': directory / 'partial-signals.json',
        }

    def remote_json(self, branch, name):
        value = git('--git-dir', str(self.remote), 'show', f'{branch}:{name}')
        return json.loads(value)

    def remote_sha(self, branch):
        return git('--git-dir', str(self.remote), 'rev-parse', f'refs/heads/{branch}')

    def test_initial_publication_bootstraps_missing_branch(self):
        files = self.write_partial(self.checkpoint())
        self.assertEqual(self.publisher.publish('dividend-partial-signals', 'partial', files),
                         'published')
        self.assertEqual(self.remote_json(
            'dividend-partial-signals', 'screening-checkpoint.json')['processed_symbols'], 1)

    def test_existing_branch_updates_and_restores_checkpoint(self):
        files = self.write_partial(self.checkpoint())
        self.publisher.publish('dividend-partial-signals', 'partial', files)
        files = self.write_partial(self.checkpoint(codes=('000001', '000002')))
        self.assertEqual(self.publisher.publish('dividend-partial-signals', 'partial', files),
                         'published')
        restored = self.root / 'restored.json'
        self.assertTrue(self.publisher.restore('dividend-partial-signals',
                                               'screening-checkpoint.json', restored))
        self.assertEqual(json.loads(restored.read_text())['processed_symbols'], 2)

    def test_incomplete_checkpoint_publishes_partial_signals(self):
        files = self.write_partial(self.checkpoint(codes=('000001', '000002')))
        self.assertEqual(self.publisher.publish(
            'dividend-partial-signals', 'partial', files), 'published')
        checkpoint = self.remote_json(
            'dividend-partial-signals', 'screening-checkpoint.json')
        partial = self.remote_json('dividend-partial-signals', 'partial-signals.json')
        self.assertEqual(checkpoint['completion_status'], 'INCOMPLETE')
        self.assertEqual(partial['processed_total'], 2)

    def test_unchanged_content_does_not_create_an_extra_commit(self):
        files = self.write_partial(self.checkpoint())
        self.publisher.publish('dividend-partial-signals', 'partial', files)
        first = self.remote_sha('dividend-partial-signals')
        self.assertEqual(self.publisher.publish('dividend-partial-signals', 'partial', files),
                         'unchanged or newer remote checkpoint preserved')
        self.assertEqual(first, self.remote_sha('dividend-partial-signals'))

    def test_initial_branch_creation_race_is_reconciled(self):
        files = self.write_partial(self.checkpoint())
        raced = []
        def create_branch(branch, attempt):
            if raced:
                return
            raced.append(True)
            repo = self.root / 'racer'
            repo.mkdir()
            git('init', cwd=repo)
            git('remote', 'add', 'origin', str(self.remote), cwd=repo)
            git('checkout', '--orphan', 'race', cwd=repo)
            git('config', 'user.name', 'concurrent', cwd=repo)
            git('config', 'user.email', 'concurrent@example.invalid', cwd=repo)
            for name, source in files.items():
                (repo / name).write_bytes(source.read_bytes())
            git('add', '--', *files.keys(), cwd=repo)
            git('commit', '-m', 'concurrent initial publication', cwd=repo)
            git('push', 'origin', f'HEAD:refs/heads/{branch}', cwd=repo)
        self.publisher.before_push = create_branch
        self.assertEqual(self.publisher.publish('dividend-partial-signals', 'partial', files),
                         'published')
        self.assertTrue(raced)

    def test_non_fast_forward_race_fetches_and_retries(self):
        files = self.write_partial(self.checkpoint())
        self.publisher.publish('dividend-partial-signals', 'partial', files)
        files = self.write_partial(self.checkpoint(codes=('000001', '000003')))
        concurrent_files = self.write_partial(
            self.checkpoint(codes=('000001', '000002')), self.root / 'concurrent-source')
        raced = []
        def concurrent_update(branch, attempt):
            if raced:
                return
            raced.append(True)
            repo = self.root / 'racer'
            git('clone', '--branch', branch, str(self.remote), str(repo))
            git('config', 'user.name', 'concurrent', cwd=repo)
            git('config', 'user.email', 'concurrent@example.invalid', cwd=repo)
            for name, source in concurrent_files.items():
                (repo / name).write_bytes(source.read_bytes())
            git('add', '--', *concurrent_files.keys(), cwd=repo)
            git('commit', '-m', 'concurrent checkpoint progress', cwd=repo)
            git('push', 'origin', branch, cwd=repo)
        self.publisher.before_push = concurrent_update
        self.assertEqual(self.publisher.publish('dividend-partial-signals', 'partial', files),
                         'published')
        checkpoint = self.remote_json('dividend-partial-signals', 'screening-checkpoint.json')
        self.assertEqual(checkpoint['processed_symbols'], 3)
        self.assertEqual({row['code'] for row in checkpoint['rows']},
                         {'000001', '000002', '000003'})
        partial = self.root / 'partial-signals.json'
        self.assertFalse(self.publisher.restore(
            'dividend-partial-signals', 'partial-signals.json', partial))

    def test_retry_exhaustion_fails_without_overwriting_remote(self):
        files = self.write_partial(self.checkpoint())
        self.publisher.publish('dividend-partial-signals', 'partial', files)
        first = self.remote_sha('dividend-partial-signals')
        hook = self.remote / 'hooks' / 'pre-receive'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        files = self.write_partial(self.checkpoint(codes=('000001', '000002')))
        with self.assertRaisesRegex(RuntimeError, 'after 3 attempts'):
            self.publisher.publish('dividend-partial-signals', 'partial', files)
        self.assertEqual(first, self.remote_sha('dividend-partial-signals'))

    def test_permission_failure_is_reported_without_missing_branch_fallback(self):
        files = self.write_partial(self.checkpoint())
        hook = self.remote / 'hooks' / 'pre-receive'
        hook.write_text('#!/bin/sh\necho "Permission denied by remote" >&2\nexit 1\n')
        hook.chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, 'permission/authentication failure'):
            self.publisher.publish('dividend-partial-signals', 'partial', files)

    def test_transport_failure_is_not_treated_as_missing_branch(self):
        missing_remote = self.root / 'does-not-exist.git'
        git('remote', 'set-url', 'origin', str(missing_remote), cwd=self.workspace)
        publisher = GitPublisher(self.workspace, attempts=1, backoff=0, sleep=lambda _: None)
        files = self.write_partial(self.checkpoint())
        with self.assertRaisesRegex(RuntimeError, 'Cannot inspect remote branch'):
            publisher.publish('dividend-partial-signals', 'partial', files)

    def test_older_checkpoint_cannot_replace_newer_session(self):
        newer = self.checkpoint(session='new', as_of='2026-12-18',
                                created_at='2026-12-18T12:00:00+00:00')
        older = self.checkpoint(session='old', as_of='2026-12-17',
                                created_at='2026-12-17T12:00:00+00:00')
        self.assertEqual(merge_checkpoints(newer, older), newer)

    def test_complete_branch_keeps_newer_snapshot_and_rejects_partial_result(self):
        branch = 'dividend-signals'
        existing = {
            'as_of': '2026-12-18', 'published_at': '2026-12-18T12:00:00+00:00',
            'partial': False, 'publication_status': 'COMPLETE',
            'universe_verified': True, 'unprocessed': 0, 'query_failed': 0,
            'candidates': [],
        }
        (self.source / 'signals.json').write_text(json.dumps(existing))
        complete_files = {'signals.json': self.source / 'signals.json'}
        self.publisher.publish(branch, 'complete', complete_files)
        initial = self.remote_sha(branch)
        older = dict(existing, as_of='2026-12-17')
        (self.source / 'signals.json').write_text(json.dumps(older))
        self.assertEqual(self.publisher.publish(branch, 'complete', complete_files),
                         'unchanged or newer remote checkpoint preserved')
        self.assertEqual(initial, self.remote_sha(branch))
        (self.source / 'signals.json').write_text(json.dumps(dict(existing, partial=True)))
        with self.assertRaisesRegex(RuntimeError, 'incomplete or unverified'):
            self.publisher.publish(branch, 'complete', complete_files)

    def test_completed_checkpoint_replaces_partial_state_without_promoting_signals(self):
        branch = 'dividend-partial-signals'
        partial_files = self.write_partial(self.checkpoint())
        self.publisher.publish(branch, 'partial', partial_files)
        complete = self.checkpoint(codes=('000001', '000002', '000003'))
        complete.update({'completion_status': 'COMPLETE', 'processed_symbols': 3,
                         'remaining_symbols': 0})
        source = self.source / 'complete-checkpoint.json'
        source.write_text(json.dumps(complete))
        self.assertEqual(self.publisher.publish(
            branch, 'complete-checkpoint', {'screening-checkpoint.json': source}),
            'published')
        saved = self.remote_json(branch, 'screening-checkpoint.json')
        self.assertEqual(saved['completion_status'], 'COMPLETE')
        partial = subprocess.run(
            ['git', '--git-dir', str(self.remote), 'show', f'{branch}:partial-signals.json'],
            text=True, capture_output=True, check=False)
        self.assertNotEqual(partial.returncode, 0)

    def test_completed_checkpoint_without_partial_file_preserves_registry(self):
        complete = self.checkpoint(codes=('000001', '000002', '000003'))
        complete.update({'completion_status': 'COMPLETE', 'processed_symbols': 3,
                         'remaining_symbols': 0})
        checkpoint_source = self.source / 'complete-checkpoint.json'
        checkpoint_source.write_text(json.dumps(complete))

        risk_items = {
            f'{100000 + index:06d}': {
                'fingerprint': f'risk-{index}',
                'reason': 'suspended_liquidation_or_managed',
                'kind': 'risk',
                'updated_as_of': '2026-12-14',
            }
            for index in range(46)
        }
        registry = {'version': 1, 'items': risk_items}
        registry_source = self.source / 'exclusion-registry.json'
        registry_source.write_text(json.dumps(registry))
        registry_branch = 'dividend-screen-state'
        self.assertEqual(self.publisher.publish(
            registry_branch, 'registry',
            {'exclusion-registry.json': registry_source}), 'published')
        registry_sha = self.remote_sha(registry_branch)

        branch = 'dividend-partial-signals'
        self.assertEqual(self.publisher.publish(
            branch, 'complete-checkpoint',
            {'screening-checkpoint.json': checkpoint_source}), 'published')
        checkpoint_sha = self.remote_sha(branch)
        partial_inputs = self.write_partial(
            complete, self.source / 'complete-publication-input')
        self.assertEqual(self.publisher.publish(
            branch, 'partial', partial_inputs),
            'unchanged or newer remote checkpoint preserved')
        saved = self.remote_json(branch, 'screening-checkpoint.json')
        self.assertEqual(saved, complete)
        self.assertEqual(saved['completion_status'], 'COMPLETE')
        self.assertEqual(saved['processed_symbols'], 3)
        self.assertEqual({row['code'] for row in saved['rows']},
                         {'000001', '000002', '000003'})
        self.assertEqual(self.remote_sha(branch), checkpoint_sha)
        partial = subprocess.run(
            ['git', '--git-dir', str(self.remote), 'show', f'{branch}:partial-signals.json'],
            text=True, capture_output=True, check=False)
        self.assertNotEqual(partial.returncode, 0)
        self.assertEqual(self.remote_json(
            registry_branch, 'exclusion-registry.json'), registry)
        self.assertEqual(self.remote_sha(registry_branch), registry_sha)

    def test_verified_recovery_promotion_remains_publishable(self):
        snapshot = {
            'as_of': '2026-11-09',
            'scan_date': '2026-11-10',
            'published_at': '2026-11-20T12:00:00+09:00',
            'source_sha': 'a' * 40,
            'partial': True,
            'one_off_partial': True,
            'universe_verified': True,
            'unprocessed': 0,
            'recovery_allowed_date': '2026-11-20',
            'candidates': [{'code': '000001', 'status': 'PASS'}],
        }
        source = self.source / 'signals.json'
        source.write_text(json.dumps(snapshot))
        self.assertEqual(self.publisher.publish(
            'dividend-signals', 'complete', {'signals.json': source}), 'published')
        self.assertTrue(self.remote_json('dividend-signals', 'signals.json')['one_off_partial'])

    def test_checkpoint_age_and_identity_are_validated(self):
        checkpoint = self.checkpoint()
        valid, reason = validate_checkpoint(
            checkpoint, session_id='session-a', as_of='2026-12-18',
            universe_fingerprint='fingerprint-session-a',
            universe_codes={'000001', '000002', '000003'},
            now=datetime(2026, 12, 19, tzinfo=timezone.utc))
        self.assertIsNone(reason)
        self.assertIsNotNone(valid)
        stale, reason = validate_checkpoint(
            checkpoint, session_id='session-a', as_of='2026-12-18',
            universe_fingerprint='fingerprint-session-a',
            universe_codes={'000001', '000002', '000003'},
            now=datetime(2027, 1, 5, tzinfo=timezone.utc))
        self.assertIsNone(stale)
        self.assertEqual(reason, 'checkpoint is stale')
        incompatible, reason = validate_checkpoint(
            checkpoint, session_id='other', as_of='2026-12-18',
            universe_fingerprint='fingerprint-session-a',
            universe_codes={'000001', '000002', '000003'})
        self.assertIsNone(incompatible)
        self.assertIn('different screening session', reason)

    def test_same_session_concurrent_progress_is_unioned_without_duplicates(self):
        first = self.checkpoint(codes=('000001',))
        second = self.checkpoint(codes=('000002',))
        merged = merge_checkpoints(first, second)
        self.assertEqual(merged['processed_symbols'], 2)
        self.assertEqual(merged['remaining_symbols'], 1)
        self.assertEqual([row['code'] for row in merged['rows']], ['000001', '000002'])
        duplicate = merge_checkpoints(merged, second)
        self.assertEqual(duplicate['processed_symbols'], 2)

    def test_continuation_is_bounded_and_requires_progress_and_durable_state(self):
        partial = {'partial': True, 'unprocessed': 10, 'universe_verified': True,
                   'screening_session_id': 'session-a',
                   'consecutive_no_progress_batches': 0}
        self.assertEqual(continuation_decision(
            partial, chain_count=0, max_chain_count=1,
            max_no_progress_batches=2, checkpoint_published=True),
            (True, 'continuation is safe to dispatch', False))
        dispatch, reason, limit = continuation_decision(
            partial, chain_count=1, max_chain_count=1,
            max_no_progress_batches=2, checkpoint_published=True)
        self.assertFalse(dispatch)
        self.assertTrue(limit)
        self.assertIn('continuation limit reached', reason)
        dispatch, reason, _ = continuation_decision(
            dict(partial, consecutive_no_progress_batches=2), chain_count=0,
            max_chain_count=2, max_no_progress_batches=2,
            checkpoint_published=True)
        self.assertFalse(dispatch)
        self.assertIn('no-progress', reason)
        dispatch, reason, _ = continuation_decision(
            partial, chain_count=0, max_chain_count=2,
            max_no_progress_batches=2, checkpoint_published=False)
        self.assertFalse(dispatch)
        self.assertIn('publication did not succeed', reason)
        self.assertFalse(continuation_decision(
            dict(partial, partial=False), chain_count=0, max_chain_count=2,
            max_no_progress_batches=2, checkpoint_published=True)[0])
        blocked = dict(partial, blocker='official API unavailable')
        self.assertEqual(continuation_decision(
            blocked, chain_count=0, max_chain_count=2,
            max_no_progress_batches=2, checkpoint_published=True)[1],
            'screening blocked; continuation not dispatched')
        expired = dict(partial, chain_started_at='2026-12-18T00:00:00+00:00')
        dispatch, reason, limit = continuation_decision(
            expired, chain_count=0, max_chain_count=10,
            max_no_progress_batches=2, max_chain_runtime_minutes=60,
            checkpoint_published=True,
            now=datetime(2026, 12, 18, 1, 0, tzinfo=timezone.utc))
        self.assertFalse(dispatch)
        self.assertTrue(limit)
        self.assertIn('runtime reached', reason)

    def test_workflow_forwards_bounded_inputs_and_never_chains_after_cancel(self):
        workflow = Path('.github/workflows/dividend-value-screen.yml').read_text(
            encoding='utf-8')
        self.assertIn('if: success() && inputs.promote_existing != true', workflow)
        self.assertIn('-f max_symbols="$MAX_SYMBOLS"', workflow)
        self.assertNotIn('-f max_symbols=500', workflow)
        for name in ('max_chain_count', 'max_no_progress_batches',
                     'max_failure_retries', 'max_chain_runtime_minutes'):
            self.assertIn(f'-f {name}="$', workflow)
        self.assertIn('MAX_SYMBOLS: ${{ inputs.max_symbols || \'500\' }}', workflow)


if __name__ == '__main__':
    unittest.main()
