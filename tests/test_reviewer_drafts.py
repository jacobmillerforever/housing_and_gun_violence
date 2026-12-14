"""Private owner saves, stale edits and release retries using isolated synthetic labels."""
import csv
from functools import partial
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import threading

import pytest
import pandas as pd

SITE = Path(__file__).resolve().parents[1] / 'sites/chicago-land'
sys.path.insert(0, str(SITE))
from preview_citywide import AtlasPreview, OwnerPreviewServer
from reviewer_http import OwnerEditor, reopen_if_running
from reviewer_store import DraftStore, EditorError


PLOT = 'plot_' + 'a' * 20
VALID = {(PLOT, 2019): 'V', (PLOT, 2020): 'C'}


def label(year, state, version=0):
    return {'year': year, 'state': state, 'version': version, 'note': 'synthetic fixture'}


def selection(year, version):
    return {'plot_id': PLOT, 'year': year, 'version': version}


def test_ordered_batch_approval_respects_exceptions_and_prior_labels(tmp_path):
    ids = [f'plot_{i:020x}' for i in range(10)]
    roster = [dict(id=pid, first=i != 1, onset=2020) for i, pid in enumerate(ids)]
    valid = {(pid, year): state for pid in ids for year, state in [(2019, 'V'), (2020, 'C')]}
    store = DraftStore(tmp_path, valid, roster=roster)

    def items(pid):
        return [dict(plot_id=pid, year=year, state=valid[pid, year]) for year in (2019, 2020)]

    assert [p['id'] for p in store.batch()['plots']] == ids[:1] + ids[2:]
    assert store.batch()['pageSize'] == 8
    store.save(ids[0], [label(2020, 'R')])
    store.defer(ids[2], True)
    for invalid in [items(ids[2]), items(ids[1]), items(ids[-1]), items(ids[0]),
                    [dict(plot_id=ids[4], year=2019, state='C')], items(ids[3])]:
        with pytest.raises(EditorError):
            store.approve(0, items(ids[3]) + invalid)
        assert store.load(ids[3])['labels'] == []
    batch = items(ids[3]) + items(ids[0])[:1]
    assert store.approve(0, batch) == store.approve(0, batch) == {'plots': 2, 'years': 3}
    assert store.approve(1, items(ids[-1])) == {'plots': 1, 'years': 2}
    assert store.load(ids[0])['labels'][1]['note'] == 'synthetic fixture'
    reopened = DraftStore(tmp_path, valid, roster=roster)
    first, held, approved = reopened.batch()['plots'][:3]
    assert first['human'] == ['V', 'R']
    assert held['deferred'] and held['human'] == [None, None]
    assert approved['model'] == approved['human'] == ['V', 'C']
    assert all(row['version'] == 1 for row in reopened.load()['labels'])
    assert not (tmp_path / 'releases').exists()
    reopened.defer(ids[2], False)
    assert reopened.approve(0, items(ids[2]))['plots'] == 1


def test_full_history_review_preserves_notes_and_releases_hold_on_success(tmp_path):
    valid = {(PLOT, year): 'V' if year < 2020 else 'R' for year in range(2010, 2026)}
    store = DraftStore(tmp_path, valid, roster=[dict(id=PLOT, first=True, onset=2020)])
    store.defer(PLOT, True, note='Check the early years.')
    store.save(PLOT, [label(2020, 'C')])
    full = store.annual(PLOT)
    assert len(full['model']) == 16 and full['note'] == 'Check the early years.'
    labels = [dict(year=y, state=valid[PLOT, y], version=0) for y in range(2010, 2026)]
    labels[0]['state'] = 'A'
    with pytest.raises(EditorError):
        store.approve(0, [dict(plot_id=PLOT, year=2010, state='V')])
    with pytest.raises(EditorError):
        store.save(PLOT, labels[:1])
    with pytest.raises(EditorError):
        store.save(PLOT, labels[:-1], full_history=True)
    with pytest.raises(EditorError, match='newer draft'):
        store.save(PLOT, labels, full_history=True)
    assert store.batch()['plots'][0]['deferred']
    assert len(store.load()['labels']) == 1
    labels[10] = label(2020, 'C', 1)
    saved = store.save(PLOT, labels, full_history=True)
    assert store.save(PLOT, labels, full_history=True) == saved
    assert len(saved['labels']) == 16 and saved['labels'][0]['state'] == 'A'
    assert saved['labels'][10]['note'] == 'synthetic fixture'
    assert not store.batch()['plots'][0]['deferred']
    assert store.annual(PLOT)['note'] == full['note']
    assert all(row['version'] == 1 for row in saved['labels'])


def test_atomic_correction_and_release_retry(tmp_path):
    def materialize(snapshot, directory):
        directory.mkdir()
        if fail:
            raise OSError('simulated storage failure')
        return {'held_reviews': 0}

    fail = True
    store = DraftStore(tmp_path, VALID, materialize)
    store.save(PLOT, [label(2019, 'V'), label(2020, 'R')])
    with pytest.raises(EditorError, match='newer draft'):
        store.save(PLOT, [label(2019, 'O', 1), label(2020, 'B', 0)])
    assert [(r['state'], r['model_state'], r['version']) for r in store.load(PLOT)['labels']] == [('V', 'V', 1), ('R', 'C', 1)]
    with pytest.raises(OSError):
        store.publish([selection(2019, 1)])
    assert len(store.load()['labels']) == 2
    assert list((tmp_path / 'releases').iterdir()) == []
    fail = False
    first = store.publish([selection(2019, 1)])
    assert store.publish([selection(2019, 1)]) == first
    assert first['included_count'] == first['count'] == 1 and first['held_count'] == 0
    assert [r['year'] for r in store.load()['labels']] == [2020]
    second = store.publish([selection(2020, 1)])
    assert second['release_id'] != first['release_id']
    path = tmp_path / 'releases' / second['release_id'] / 'labels.csv'
    with path.open(encoding='utf-8', newline='') as source:
        assert [r['year'] for r in csv.DictReader(source)] == ['2019', '2020']
    reopened = DraftStore(tmp_path, VALID, materialize)
    assert reopened.load()['labels'] == []
    assert {r['published_version'] for r in reopened.load(PLOT)['labels']} == {1}
    reopened.save(PLOT, [label(2020, 'B', 1)])
    assert [r['version'] for r in reopened.load()['labels']] == [2]
    with pytest.raises(EditorError):
        reopened.publish([selection(2019, 1), selection(2020, 2)])


def test_held_count_applies_only_to_the_selection(tmp_path):
    def materialize(snapshot, output):
        output.mkdir()
        held = pd.read_csv(snapshot).query('year == 2019')[['plot_id', 'year']]
        held.to_parquet(output / 'held_reviews.parquet', index=False)
        return {'held_reviews': len(held)}

    store = DraftStore(tmp_path, VALID, materialize)
    store.save(PLOT, [label(2019, 'A'), label(2020, 'B')])
    first = store.publish([selection(2019, 1)])
    second = store.publish([selection(2020, 1)])
    assert (first['held_count'], first['included_count']) == (1, 0)
    assert (second['held_count'], second['included_count']) == (0, 1)
    assert store.publish([selection(2019, 1)]) == first


def test_loopback_session_and_private_endpoints(tmp_path, monkeypatch):
    handler = partial(AtlasPreview, directory=str(tmp_path / 'site'))
    with OwnerPreviewServer(('127.0.0.1', 0), handler) as server:
        server.local_assets = False
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def call(path, method='GET', data=None, **headers):
            conn = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
            try:
                if data is not None:
                    data = json.dumps(data)
                    headers['Content-Type'] = 'application/json'
                conn.request(method, '/__editor/' + path, body=data, headers=headers)
                res = conn.getresponse()
                body = res.read()
                return res, json.loads(body) if res.getheader('Content-Type').startswith('application/json') else None
            finally:
                conn.close()

        try:
            assert call('session')[0].status == 404
            assert call('unlock', 'POST', {})[0].status == 404
            store = DraftStore(tmp_path / 'private', VALID, roster=[dict(id=PLOT, first=True, onset=2020)])
            server.editor = OwnerEditor(store, server.server_port)
            server.editor.write_launcher()
            opened = []
            monkeypatch.setattr('reviewer_http.open_launcher', opened.append)
            assert reopen_if_running(store.directory, server.server_port)
            assert opened == [store.directory]
            # A stale launcher from an earlier process must never be reopened.
            server.editor = OwnerEditor(store, server.server_port)
            assert not reopen_if_running(store.directory, server.server_port)
            assert opened == [store.directory]
            assert call('session')[1] == {'editor': False}
            assert call('drafts')[0].status == 403
            assert call('batch')[0].status == 403
            assert call('session', Host='other.test')[0].status == 400
            origin = f'http://127.0.0.1:{server.server_port}'
            session, _ = call('unlock', 'POST', {'key': server.editor.key}, Origin=origin)
            assert session.status == 200
            cookie = session.getheader('Set-Cookie')
            assert 'HttpOnly' in cookie and 'SameSite=Strict' in cookie
            headers = {'Cookie': cookie.split(';')[0]}
            editor = call('session', **headers)[1]
            assert editor['editor'] is True
            url = 'plots/' + PLOT
            payload = {'labels': [label(2020, 'Y')]}
            assert call(url, 'POST', payload, Origin=origin, **headers)[0].status == 403
            approval = {'page': 0, 'items': [dict(plot_id=PLOT, year=2019, state='V')]}
            assert call('approve', 'POST', approval, Origin=origin, **headers)[0].status == 403
            headers['X-Editor-CSRF'] = editor['csrfToken']
            assert call(url, 'POST', payload, **headers)[0].status == 403
            headers['Origin'] = origin
            assert call(url, 'POST', {'labels': [label(2018, 'R')]}, **headers)[0].status == 400
            assert call(url, 'POST', payload, **headers)[1]['labels'][0]['model_state'] == 'C'
            assert call(url, **headers)[1]['labels'][0]['state'] == 'Y'
            assert call('defer', 'POST', {'plot_id': PLOT, 'deferred': True}, **headers)[1]['deferred']
            assert call('approve', 'POST', approval, **headers)[0].status == 409
            assert not call('defer', 'POST', {'plot_id': PLOT, 'deferred': False}, **headers)[1]['deferred']
            assert call('approve', 'POST', approval, **headers)[1]['years'] == 1
            assert call('batch', **headers)[1]['plots'][0]['human'] == ['V', 'Y']
            assert call('drafts')[0].status == 403
        finally:
            server.shutdown()
            thread.join()
