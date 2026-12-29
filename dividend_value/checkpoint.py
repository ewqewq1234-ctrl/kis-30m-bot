"""Durable screening checkpoint validation and race-safe Git publication."""
from datetime import datetime, timezone
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time


CHECKPOINT_SCHEMA_VERSION = 1
MAX_CHECKPOINT_AGE_DAYS = 14
PUBLISH_ATTEMPTS = 5


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def parse_timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def make_checkpoint(meta, rows, *, created_at=None):
    codes = [row['code'] for row in rows if isinstance(row, dict) and row.get('code')]
    failed = sorted({row['code'] for row in rows if row.get('query_failed')})
    completed = sorted(set(codes) - set(failed))
    checkpoint_meta = {
        key: meta[key] for key in (
            'screening_session_id', 'as_of', 'universe_fingerprint', 'universe_total',
            'scope_target_total', 'continuation_count', 'consecutive_no_progress_batches',
            'newly_processed_symbols', 'max_failure_retries', 'max_chain_count',
            'max_no_progress_batches', 'max_symbols', 'chain_started_at',
            'max_chain_runtime_minutes',
        ) if key in meta
    }
    return {
        'schema_version': CHECKPOINT_SCHEMA_VERSION,
        'session_id': meta['screening_session_id'],
        'as_of': meta['as_of'],
        'reference_date': meta['as_of'],
        'universe_fingerprint': meta['universe_fingerprint'],
        'universe_total': meta['universe_total'],
        'eligible_total': meta.get('total_eligible_symbols', meta['universe_total']),
        'screening_scope_eligible_total': meta.get(
            'screening_scope_eligible_symbols', meta['universe_total']),
        'created_at': created_at or meta.get('session_created_at') or utc_now(),
        'updated_at': meta.get('checkpoint_updated_at') or utc_now(),
        'continuation_count': meta.get('continuation_count', 0),
        'processed_symbols': len(completed),
        'remaining_symbols': max(0, meta['universe_total'] - len(completed)),
        'completed_symbols': completed,
        'failed_symbols': failed,
        'completion_status': (
            'COMPLETE' if meta.get('partial') is False and meta.get('unprocessed') == 0
            and meta.get('query_failed') == 0 else 'INCOMPLETE'),
        'metadata': checkpoint_meta,
        'rows': rows,
    }


def validate_checkpoint(value, *, session_id, as_of, universe_fingerprint,
                        universe_codes, now=None, max_age_days=MAX_CHECKPOINT_AGE_DAYS):
    if not isinstance(value, dict) or value.get('schema_version') != CHECKPOINT_SCHEMA_VERSION:
        return None, 'unsupported checkpoint schema'
    if (value.get('session_id') != session_id or value.get('as_of') != as_of
            or value.get('universe_fingerprint') != universe_fingerprint):
        return None, 'checkpoint belongs to a different screening session'
    if not isinstance(value.get('metadata'), dict):
        return None, 'checkpoint metadata is invalid'
    if value.get('universe_total') != len(universe_codes):
        return None, 'checkpoint universe size does not match'
    created = parse_timestamp(value.get('created_at'))
    now = now or datetime.now(timezone.utc)
    if created is None or (now - created).total_seconds() < 0:
        return None, 'checkpoint creation time is invalid'
    if (now - created).total_seconds() > max_age_days * 86400:
        return None, 'checkpoint is stale'
    rows = value.get('rows')
    if not isinstance(rows, list):
        return None, 'checkpoint rows are invalid'
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('code'), str)
                or row.get('code') not in universe_codes):
            return None, 'checkpoint contains a symbol outside the verified universe'
        if row['code'] in seen:
            return None, 'checkpoint contains duplicate symbols'
        if row.get('status') not in {'PASS', 'FAIL', 'REVIEW', 'EXCLUDED'}:
            return None, 'checkpoint contains an invalid screening result'
        if row.get('query_complete') is not True and row.get('query_failed') is not True:
            return None, 'checkpoint contains an unverified screening result'
        if (row.get('query_failed') is True
                and (type(row.get('retry_attempts', 0)) is not int
                     or row.get('retry_attempts', 0) < 0)):
            return None, 'checkpoint retry metadata is invalid'
        seen.add(row['code'])
    failed = {row['code'] for row in rows if row.get('query_failed')}
    completed = seen - failed
    expected_status = (
        'COMPLETE' if len(completed) == len(universe_codes) and not failed
        and all(row.get('query_complete') is True for row in rows) else 'INCOMPLETE')
    if (value.get('processed_symbols') != len(completed)
            or value.get('remaining_symbols') != len(universe_codes) - len(completed)
            or value.get('completed_symbols') != sorted(completed)
            or value.get('failed_symbols') != sorted(failed)
            or value.get('completion_status') != expected_status):
        return None, 'checkpoint progress metadata is inconsistent with its rows'
    return value, None


def _session_order(checkpoint):
    as_of = checkpoint.get('as_of') or ''
    created = parse_timestamp(checkpoint.get('created_at'))
    return as_of, created or datetime.min.replace(tzinfo=timezone.utc)


def merge_checkpoints(existing, incoming):
    """Union progress only within a session; newer sessions supersede older ones."""
    if not isinstance(existing, dict):
        return incoming
    if not isinstance(incoming, dict):
        return existing
    if (existing.get('session_id') != incoming.get('session_id')
            or existing.get('universe_fingerprint') != incoming.get('universe_fingerprint')
            or existing.get('as_of') != incoming.get('as_of')):
        return incoming if _session_order(incoming) > _session_order(existing) else existing

    merged = {}
    for source in (existing.get('rows', []), incoming.get('rows', [])):
        for row in source:
            code = row.get('code')
            if not code:
                continue
            previous = merged.get(code)
            if previous is None:
                merged[code] = row
            elif previous.get('query_failed') and not row.get('query_failed'):
                merged[code] = row
            elif bool(previous.get('query_failed')) == bool(row.get('query_failed')):
                previous_time = parse_timestamp(previous.get('checkpoint_processed_at'))
                row_time = parse_timestamp(row.get('checkpoint_processed_at'))
                if row_time and (not previous_time or row_time > previous_time):
                    merged[code] = row
    result = dict(incoming if _session_order(incoming) >= _session_order(existing) else existing)
    rows = sorted(merged.values(), key=lambda row: row['code'])
    codes = {row['code'] for row in rows}
    failed = {row['code'] for row in rows if row.get('query_failed')}
    result.update({
        'rows': rows,
        'processed_symbols': len(codes - failed),
        'remaining_symbols': max(0, result.get('universe_total', 0) - len(codes - failed)),
        'completed_symbols': sorted(codes - failed),
        'failed_symbols': sorted(failed),
        'created_at': min(existing.get('created_at', ''), incoming.get('created_at', '')),
        'updated_at': max(existing.get('updated_at', ''), incoming.get('updated_at', '')),
        'continuation_count': max(existing.get('continuation_count', 0),
                                  incoming.get('continuation_count', 0)),
    })
    result['completion_status'] = (
        'COMPLETE' if len(codes - failed) == result.get('universe_total')
        and not failed
        and all(row.get('query_complete') is True for row in rows)
        else 'INCOMPLETE')
    existing_no_progress = existing.get('metadata', {}).get(
        'consecutive_no_progress_batches', 0)
    incoming_no_progress = incoming.get('metadata', {}).get(
        'consecutive_no_progress_batches', 0)
    result.setdefault('metadata', {})['consecutive_no_progress_batches'] = max(
        existing_no_progress, incoming_no_progress)
    return result


def _valid_complete_snapshot(snapshot):
    if not isinstance(snapshot, dict):
        return False
    promoted = (snapshot.get('one_off_partial') is True
                and snapshot.get('universe_verified') is True
                and snapshot.get('unprocessed') == 0
                and snapshot.get('recovery_allowed_date'))
    complete = (snapshot.get('partial') is False
                and snapshot.get('publication_status') == 'COMPLETE'
                and snapshot.get('universe_verified') is True
                and snapshot.get('unprocessed') == 0
                and snapshot.get('query_failed') == 0)
    return bool(promoted or complete)


def _snapshot_order(snapshot):
    return (snapshot.get('as_of') or '', snapshot.get('published_at') or '')


def merge_registries(existing, incoming):
    if not isinstance(existing, dict) or existing.get('version') != 1:
        return incoming
    if not isinstance(incoming, dict) or incoming.get('version') != 1:
        return existing
    result = {'version': 1, 'items': dict(existing.get('items') or {})}
    for code, item in (incoming.get('items') or {}).items():
        old = result['items'].get(code)
        if not old or str(item.get('updated_as_of', '')) >= str(old.get('updated_as_of', '')):
            result['items'][code] = item
    return result


def continuation_decision(meta, *, chain_count, max_chain_count,
                          max_no_progress_batches, checkpoint_published,
                          max_chain_runtime_minutes=360, now=None):
    if not isinstance(meta, dict) or not isinstance(meta.get('partial'), bool):
        return False, 'screening metadata is missing or invalid', False
    if not meta['partial']:
        return False, 'screening complete', False
    blocker = meta.get('blocker')
    transient = bool(blocker) and meta.get('blocker_kind') == 'transient_transport'
    if blocker and not transient:
        return False, 'screening blocked; continuation not dispatched', False
    try:
        no_progress = int(meta.get('consecutive_no_progress_batches', 0))
        chain_limit = int(max_chain_count)
        no_progress_limit = int(max_no_progress_batches)
        max_runtime = int(max_chain_runtime_minutes)
    except (TypeError, ValueError):
        return False, 'continuation limits are invalid', False
    if no_progress >= no_progress_limit:
        return False, 'maximum consecutive no-progress batches reached', False
    if chain_count >= chain_limit:
        return False, 'continuation limit reached; checkpoint preserved for a later run', True
    chain_started = parse_timestamp(meta.get('chain_started_at'))
    if transient and chain_started is None:
        return False, 'chain start time is missing or invalid', False
    current = now or datetime.now(timezone.utc)
    if max_runtime <= 0:
        return False, 'maximum chain runtime is invalid', False
    if chain_started and (current - chain_started).total_seconds() >= max_runtime * 60:
        return False, 'maximum chain runtime reached; checkpoint preserved for a later run', True
    if transient:
        initial_retry = (
            meta.get('retry_transient_initial') is True
            and meta.get('universe_verified') is False
            and int(meta.get('api_calls', 0) or 0) > 0
            and not meta.get('screening_session_id'))
        verified_retry = (
            meta.get('universe_verified') is True
            and bool(meta.get('screening_session_id'))
            and int(meta.get('unprocessed', 0) or 0) > 0
            and checkpoint_published)
        if initial_retry or verified_retry:
            return True, 'transient transport failure; safe to retry continuation', False
        return False, 'transient failure lacks a verified resumable state', False
    if meta.get('universe_verified') is not True or not meta.get('screening_session_id'):
        return False, 'verified screening session is unavailable', False
    try:
        remaining = int(meta['unprocessed'])
    except (KeyError, TypeError, ValueError):
        return False, 'remaining or progress count is invalid', False
    if remaining <= 0:
        return False, 'no unprocessed symbols remain', False
    if not checkpoint_published:
        return False, 'durable checkpoint publication did not succeed', False
    return True, 'continuation is safe to dispatch', False


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _write_json(path, value):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n',
                          encoding='utf-8')


class GitPublisher:
    def __init__(self, workspace, *, attempts=PUBLISH_ATTEMPTS, backoff=1,
                 sleep=time.sleep, before_push=None):
        self.workspace = Path(workspace)
        self.attempts = attempts
        self.backoff = backoff
        self.sleep = sleep
        self.before_push = before_push
        self.extraheader = None
        self.git_env = os.environ.copy()
        self.remote_url = self._run(['git', 'remote', 'get-url', 'origin'],
                                    cwd=self.workspace).stdout.strip()
        config = subprocess.run(
            ['git', '-C', str(self.workspace), 'config', '--get',
             'http.https://github.com/.extraheader'],
            text=True, capture_output=True, check=False)
        self.extraheader = config.stdout.strip() if config.returncode == 0 else None
        self.git_env = os.environ.copy()
        if self.extraheader:
            config_count = int(self.git_env.get('GIT_CONFIG_COUNT', '0'))
            self.git_env['GIT_CONFIG_COUNT'] = str(config_count + 1)
            self.git_env[f'GIT_CONFIG_KEY_{config_count}'] = (
                'http.https://github.com/.extraheader')
            self.git_env[f'GIT_CONFIG_VALUE_{config_count}'] = self.extraheader

    def _run(self, args, *, cwd, check=True):
        result = subprocess.run(args, cwd=cwd, env=self.git_env,
                                text=True, capture_output=True, check=False)
        if check and result.returncode:
            detail = (result.stderr or result.stdout).strip()
            raise RuntimeError(f"Git command failed ({' '.join(args[:3])}): {detail}")
        return result

    def _branch_exists(self, repo, branch):
        result = self._run(['git', 'ls-remote', '--exit-code', 'origin',
                            f'refs/heads/{branch}'], cwd=repo, check=False)
        if result.returncode == 0:
            return True
        if result.returncode == 2 and not result.stdout.strip():
            return False
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f'Cannot inspect remote branch {branch}: {detail}')

    def restore(self, branch, remote_file, destination):
        with tempfile.TemporaryDirectory(prefix='dividend-restore-') as tmp:
            repo = Path(tmp)
            self._run(['git', 'init', '-q'], cwd=repo)
            self._run(['git', 'remote', 'add', 'origin', self.remote_url], cwd=repo)
            if not self._branch_exists(repo, branch):
                return False
            self._run(['git', 'fetch', '-q', 'origin',
                       f'refs/heads/{branch}:refs/remotes/origin/{branch}'], cwd=repo)
            result = self._run(['git', 'show', f'FETCH_HEAD:{remote_file}'],
                               cwd=repo, check=False)
            if result.returncode:
                return False
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            Path(destination).write_text(result.stdout, encoding='utf-8')
            return True

    def _prepare_repo(self, repo, branch):
        self._run(['git', 'init', '-q'], cwd=repo)
        self._run(['git', 'remote', 'add', 'origin', self.remote_url], cwd=repo)
        exists = self._branch_exists(repo, branch)
        if exists:
            self._run(['git', 'fetch', '-q', 'origin',
                       f'refs/heads/{branch}:refs/remotes/origin/{branch}'], cwd=repo)
            self._run(['git', 'checkout', '-q', '-B', 'publish',
                       f'refs/remotes/origin/{branch}'], cwd=repo)
        else:
            self._run(['git', 'checkout', '-q', '--orphan', 'publish'], cwd=repo)
        return exists

    def _files_for_policy(self, strategy, files, repo):
        sources = {dest: Path(source) for dest, source in files.items()}
        remote_values = {name: _read_json(repo / name) for name in sources}
        incoming = {name: _read_json(source) for name, source in sources.items()}
        if any(value is None for value in incoming.values()):
            raise RuntimeError('Publication source is missing or invalid JSON')

        if strategy == 'partial':
            checkpoint_name = 'screening-checkpoint.json'
            checkpoint = merge_checkpoints(remote_values.get(checkpoint_name),
                                           incoming[checkpoint_name])
            if checkpoint.get('completion_status') == 'COMPLETE':
                return {checkpoint_name: checkpoint}
            if checkpoint.get('completion_status') != 'INCOMPLETE':
                raise RuntimeError('Refusing to publish a complete checkpoint as partial signals')
            template = incoming.get('partial-signals.json') or {}
            existing_template = remote_values.get('partial-signals.json') or {}
            if (existing_template.get('screening_session_id') == checkpoint.get('session_id')
                    and existing_template.get('processed_total', 0) > template.get('processed_total', 0)):
                template = existing_template
            rows = checkpoint.get('rows', [])
            counts = {status: sum(row.get('status') == status for row in rows)
                      for status in ('PASS', 'FAIL', 'REVIEW', 'EXCLUDED')}
            template.update({
                'partial': True,
                'publication_status': 'PARTIAL_CHECKPOINT',
                'screening_session_id': checkpoint.get('session_id'),
                'as_of': checkpoint.get('as_of'),
                'universe_verified': True,
                'universe_total': checkpoint.get('universe_total'),
                'processed_total': len(rows),
                'unprocessed': checkpoint.get('remaining_symbols'),
                'query_failed': len(checkpoint.get('failed_symbols', [])),
                'counts': counts,
                'candidates': [row for row in rows if row.get('status') == 'PASS'],
            })
            return {'partial-signals.json': template, checkpoint_name: checkpoint}
        if strategy == 'complete-checkpoint':
            name = 'screening-checkpoint.json'
            checkpoint = merge_checkpoints(remote_values.get(name), incoming[name])
            if checkpoint.get('completion_status') != 'COMPLETE':
                raise RuntimeError('Refusing to persist an incomplete screening checkpoint as complete')
            return {name: checkpoint}
        if strategy == 'complete':
            name = 'signals.json'
            proposed = incoming[name]
            if not _valid_complete_snapshot(proposed):
                raise RuntimeError('Refusing to publish an incomplete or unverified complete snapshot')
            existing = remote_values.get(name)
            if existing and _valid_complete_snapshot(existing) and _snapshot_order(existing) > _snapshot_order(proposed):
                return {name: existing}
            return {name: proposed}
        if strategy == 'registry':
            name = 'exclusion-registry.json'
            return {name: merge_registries(remote_values.get(name), incoming[name])}
        raise ValueError(f'Unknown Git publication strategy: {strategy}')

    def publish(self, branch, strategy, files):
        for attempt in range(1, self.attempts + 1):
            with tempfile.TemporaryDirectory(prefix='dividend-publish-') as tmp:
                repo = Path(tmp)
                self._prepare_repo(repo, branch)
                values = self._files_for_policy(strategy, files, repo)
                for name, value in values.items():
                    _write_json(repo / name, value)
                self._run(['git', 'config', 'user.name', 'kis-bot'], cwd=repo)
                self._run(['git', 'config', 'user.email', 'kis-bot@users.noreply.github.com'],
                          cwd=repo)
                if (strategy == 'complete-checkpoint'
                        or (strategy == 'partial' and 'partial-signals.json' not in values)):
                    (repo / 'partial-signals.json').unlink(missing_ok=True)
                    self._run(['git', 'add', '-A'], cwd=repo)
                else:
                    self._run(['git', 'add', '--', *values.keys()], cwd=repo)
                diff = self._run(['git', 'diff', '--cached', '--quiet'], cwd=repo, check=False)
                if diff.returncode == 0:
                    return 'unchanged or newer remote checkpoint preserved'
                self._run(['git', 'commit', '-q', '-m',
                           f'Publish dividend {strategy} checkpoint'], cwd=repo)
                if self.before_push:
                    self.before_push(branch, attempt)
                pushed = self._run(['git', 'push', 'origin', f'HEAD:refs/heads/{branch}'],
                                   cwd=repo, check=False)
                if pushed.returncode == 0:
                    return 'published'
                detail = (pushed.stderr or pushed.stdout).strip()
                lowered = detail.lower()
                if any(marker in lowered for marker in
                       ('authentication failed', 'permission denied', '403',
                        'write access', 'repository not found')):
                    raise RuntimeError(f'Git push permission/authentication failure: {detail}')
                if attempt < self.attempts:
                    self.sleep(self.backoff * attempt)
                    continue
                raise RuntimeError(f'Git push failed after {self.attempts} attempts: {detail}')
        raise RuntimeError(f'Git push failed after {self.attempts} attempts')


def _parse_files(values):
    result = {}
    for value in values:
        if '=' not in value:
            raise ValueError('--file must be REMOTE_PATH=LOCAL_PATH')
        remote, local = value.split('=', 1)
        result[remote] = local
    return result


def main(argv=None):
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest='command', required=True)
    restore = subparsers.add_parser('restore')
    restore.add_argument('--branch', required=True)
    restore.add_argument('--file', required=True)
    restore.add_argument('--destination', required=True)
    publish = subparsers.add_parser('publish')
    publish.add_argument('--workspace', default=os.getcwd())
    publish.add_argument('--branch', required=True)
    publish.add_argument('--strategy',
                         choices=('partial', 'complete', 'complete-checkpoint', 'registry'),
                         required=True)
    publish.add_argument('--file', action='append', required=True)
    decision = subparsers.add_parser('decide')
    decision.add_argument('--metadata', required=True)
    decision.add_argument('--chain-count', type=int, required=True)
    decision.add_argument('--max-chain-count', type=int, required=True)
    decision.add_argument('--max-no-progress-batches', type=int, required=True)
    decision.add_argument('--max-chain-runtime-minutes', type=int, required=True)
    decision.add_argument('--checkpoint-published', choices=('true', 'false'), required=True)
    args = parser.parse_args(argv)
    if args.command == 'decide':
        meta = _read_json(args.metadata)
        dispatch, reason, limit_reached = continuation_decision(
            meta, chain_count=args.chain_count, max_chain_count=args.max_chain_count,
            max_no_progress_batches=args.max_no_progress_batches,
            max_chain_runtime_minutes=args.max_chain_runtime_minutes,
            checkpoint_published=args.checkpoint_published == 'true')
        print(json.dumps({'dispatch': dispatch, 'reason': reason,
                          'limit_reached': limit_reached}))
        return 0
    publisher = GitPublisher(getattr(args, 'workspace', os.getcwd()))
    if args.command == 'restore':
        found = publisher.restore(args.branch, args.file, args.destination)
        print('restored' if found else 'no checkpoint on remote branch')
        return 0
    print(publisher.publish(args.branch, args.strategy, _parse_files(args.file)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
