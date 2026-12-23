"""Self-hosted: uploads are processed in-process, without the batch pipeline. [fork-only]

The first test is the early warning for upstream syncs: our upload code still calls
upstream helpers, and upstream can delete or change one with no merge conflict.
"""

import ast
import asyncio
import importlib
import inspect
import io
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault('ENCRYPTION_SECRET', 'omi_test_secret_for_selfhosted_sync_upload')

from routers import selfhosted_sync as upload  # noqa: E402
from utils.sync import selfhosted_pipeline as pipeline  # noqa: E402

BACKEND = Path(__file__).resolve().parents[2]
NAME = 'audio_abc_opus_fs320_16000_1_1780000000.bin'


# ── every upstream helper that we call exists and accepts our arguments ───────


def _problems(module):
    tree = ast.parse(Path(module.__file__).read_text())
    problems, names = [], dict(vars(module))
    local = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for node in ast.walk(tree):  # imports inside functions fail only when they run
        if isinstance(node, ast.ImportFrom) and node.module != '__future__':
            source = importlib.import_module(node.module)
            for alias in node.names:
                if hasattr(source, alias.name):
                    names.setdefault(alias.asname or alias.name, getattr(source, alias.name))
                else:
                    try:
                        importlib.import_module(f'{node.module}.{alias.name}')
                    except ImportError:
                        problems.append(f'line {node.lineno}: {node.module}.{alias.name} is gone')

    def resolve(node):
        if isinstance(node, ast.Name) and node.id not in local:
            return names.get(node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            owner = names.get(node.value.id)
            if inspect.ismodule(owner):
                if not hasattr(owner, node.attr):
                    problems.append(f'line {node.lineno}: {owner.__name__}.{node.attr} is gone')
                return getattr(owner, node.attr, None)
        return None

    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        fn, args = resolve(call.func), call.args
        if fn is names.get('run_blocking') and len(args) > 1:
            fn, args = resolve(args[1]), args[2:]
        if not inspect.isfunction(fn):
            continue
        open_ended = any(isinstance(a, ast.Starred) for a in args) or any(k.arg is None for k in call.keywords)
        signature = inspect.signature(fn)
        bind = signature.bind_partial if open_ended else signature.bind
        try:
            bind(
                *[None for a in args if not isinstance(a, ast.Starred)],
                **{k.arg: None for k in call.keywords if k.arg},
            )
        except TypeError as error:
            problems.append(f'line {call.lineno}: {fn.__module__}.{fn.__name__}: {error}')
    return sorted(set(problems))


@pytest.mark.parametrize('module', [upload, pipeline], ids=['route', 'pipeline'])
def test_upstream_helpers_still_match(module):
    assert _problems(module) == []


# ── the route ─────────────────────────────────────────────────────────────────


def test_route_takes_over_only_when_self_hosted():
    probe = (
        "from routers.sync import router\n"
        "print(*[r.endpoint.__module__ for r in router.routes"
        " if r.path in ('/v2/sync-local-files', '/v2/capture-receipts/upload')])\n"
    )

    def owners(value):
        env = {**os.environ, 'SELF_HOSTED': value}
        out = subprocess.run(
            [sys.executable, '-c', probe], cwd=BACKEND, env=env, capture_output=True, text=True, check=True
        )
        return out.stdout.split()[-2:]

    assert owners('true') == ['routers.selfhosted_sync'] * 2
    assert owners('') == ['routers.sync'] * 2


def test_moved_upstream_routes_fail_at_startup():
    with pytest.raises(RuntimeError, match='upstream moved the upload routes'):
        upload.replace_upload_routes(APIRouter())


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    seen = {'tasks': [], 'jobs': [], 'runs': [], 'released': [], 'claim': {'outcome': 'acquired'}, 'lock': 'token'}

    async def run(*args, **kwargs):
        seen['runs'].append((args, kwargs, [Path(p).read_bytes() for p in args[2]]))

    monkeypatch.setattr(upload, 'prepare_sync_uploads', lambda files, uid: files)
    monkeypatch.setattr(upload, 'get_sync_ledger_fence_mode', lambda: upload.SyncLedgerFenceMode.LEGACY)
    monkeypatch.setattr(upload, 'create_sync_job', lambda uid, **kw: seen['jobs'].append(kw))
    monkeypatch.setattr(upload, 'claim_sync_content', lambda *a: seen['claim'])
    monkeypatch.setattr(upload, 'release_sync_content_claim', lambda *a: seen['released'].append(a))
    monkeypatch.setattr(upload, 'try_acquire_job_run_lock', lambda job_id: seen['lock'])
    monkeypatch.setattr(upload, 'archive_mobile_batch_raw_files', lambda *a: [])
    monkeypatch.setattr(upload, 'delete_sync_job', lambda job_id: None)
    monkeypatch.setattr(upload, 'mark_job_completed', lambda job_id, result: None)
    start = upload.start_background_task

    def start_and_track(coro, **kwargs):
        seen['tasks'].append(start(coro, **kwargs))

    monkeypatch.setattr(upload, 'start_background_task', start_and_track)
    monkeypatch.setattr(upload, 'run_full_pipeline_background_async', run)
    monkeypatch.setattr(upload, 'classify_sync_lane', _classify_at(1780000060))
    app = FastAPI()
    app.add_api_route('/upload', upload.sync_local_files_v2, methods=['POST'])
    app.dependency_overrides[upload.auth.get_current_user_uid] = lambda: 'uid'
    with TestClient(app, raise_server_exceptions=False) as client:

        def post(*names, **params):
            files = [('files', (n, io.BytesIO(n.encode()))) for n in names]
            response = client.post('/upload', files=files, params=params)
            client.portal.call(_settled, seen['tasks'])
            return response

        seen['post'] = post
        yield seen


async def _settled(tasks):
    await asyncio.gather(*tasks)


def _classify_at(now):
    original = upload.classify_sync_lane
    return lambda names, **kw: original(names, **{'now': now, **kw})


def test_recording_is_queued_and_processed(server):
    response = server['post'](NAME, conversation_id='conv-1')
    assert response.status_code == 202, response.text
    body = response.json()
    assert (body['status'], body['lane'], body['total_files']) == ('queued', 'fresh', 1)
    [(args, kwargs, contents)] = server['runs']
    assert contents == [NAME.encode()]  # the files are still there when the work starts
    assert args[0] == body['job_id'] and args[4] is False and args[6] == 'conv-1'
    assert kwargs['inline_run_lock_token'] == 'token' and kwargs['sync_lane'] == 'fresh'
    assert server['jobs'][0]['dispatch_mode'] == 'inline'


def test_old_recording_without_capture_proof_is_accepted(server, monkeypatch):
    # Every pendant recording from the iOS app. Upstream needs a separate queue for these.
    monkeypatch.setattr(upload, 'classify_sync_lane', _classify_at(1780000000))
    monkeypatch.setenv('SYNC_FRESH_MAX_AGE_SECONDS', '60')
    response = server['post']('audio_abc_opus_fs320_16000_1_1779000000.bin')
    assert (response.status_code, response.json()['lane']) == (202, 'fresh')


def test_one_bad_timestamp_does_not_refuse_the_others(server):
    bad = 'audio_abc_opus_fs320_16000_1_4102444800.bin'  # year 2100
    assert server['post'](NAME, bad).status_code == 202
    assert server['runs'][0][2] == [NAME.encode()]
    assert server['post'](bad).status_code == 400
    assert len(server['runs']) == 1


def test_same_audio_twice_does_not_run_twice(server):
    server['claim'] = {'outcome': 'busy', 'job_id': 'first'}
    response = server['post'](NAME)
    assert (response.status_code, response.json()['job_id']) == (409, 'first')
    server['claim'] = {'outcome': 'completed', 'result': {'total_segments': 3}}
    response = server['post'](NAME)
    assert (response.json()['status'], response.json()['total_segments']) == ('completed', 3)
    assert server['runs'] == []


def test_no_lock_means_no_202_and_the_claim_is_freed(server):
    server['lock'] = None
    assert server['post'](NAME).status_code == 500
    assert len(server['released']) == 1 and server['runs'] == []
    assert not list(Path('syncing').glob('uid/*'))


def test_one_pipeline_at_a_time_by_default(monkeypatch):
    async def limit():
        return pipeline._get_sync_pipeline_semaphore()._value

    monkeypatch.delenv('SYNC_INLINE_FRESH_CONCURRENCY', raising=False)
    assert asyncio.run(limit()) == 1
    monkeypatch.setenv('SYNC_INLINE_FRESH_CONCURRENCY', '3')
    assert asyncio.run(limit()) == 3
