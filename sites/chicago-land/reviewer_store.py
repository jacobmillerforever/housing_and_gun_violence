"""Private local human-label revisions and explicit, immutable model-data releases."""
import csv
import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


STATES = ('R', 'N', 'B', 'C', 'A', 'Y', 'O', 'V')
BATCH_SIZE = 8
YEARS = range(2010, 2026)
SNAPSHOT_COLUMNS = ('plot_id', 'year', 'state', 'model_state', 'note', 'version', 'published_at')
ROOT = Path(__file__).resolve().parents[2]
PRIVATE = ROOT / 'data/private/reviewer-labels'
HEADS = '''SELECT r.*, coalesce(p.version, 0) AS published_version
           FROM revisions r JOIN (
               SELECT plot_id, year, max(version) AS version FROM revisions GROUP BY plot_id, year
           ) h USING (plot_id, year, version)
           LEFT JOIN published p USING (plot_id, year)'''


class EditorError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def review_years(plots, histories):
    """Use the actual parcel's onset and the original annual panel to anchor every edit."""
    years = {p['id']: YEARS if p['first'] else (p['onset'] - 1, p['onset']) for p in plots}
    valid = {}
    with histories.open(encoding='utf-8', newline='') as handle:
        for row in csv.DictReader(handle):
            for selected in years.get(row['plot_id'], ()):
                state = row[str(selected)]
                if state not in STATES:
                    raise ValueError(f"Unexpected panel label for {row['plot_id']} in {selected}")
                valid[row['plot_id'], selected] = state
    if len(valid) != sum(map(len, years.values())):
        raise ValueError('Incomplete parcel histories for the reviewer index')
    return valid


def materialize_model(snapshot, output):
    # The training-data importer is kept with the replication code and is loaded only on publish.
    import sys
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from model.reviewer_labels import materialize
    return materialize(snapshot, output)


class DraftStore:
    def __init__(self, directory, valid, materialize=materialize_model, *, roster=()):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = self.directory / 'review.sqlite3'
        self.valid = valid
        self.plots = {plot for plot, year in valid}
        self.first = {p['id']: p for p in roster if p['first']}
        self.materialize = materialize
        with closing(self.connect()) as db, db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS revisions (
                    plot_id TEXT NOT NULL, year INTEGER NOT NULL, version INTEGER NOT NULL,
                    state TEXT NOT NULL, model_state TEXT NOT NULL, note TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY(plot_id, year, version));
                CREATE TABLE IF NOT EXISTS published (
                    plot_id TEXT NOT NULL, year INTEGER NOT NULL, version INTEGER NOT NULL,
                    published_at TEXT NOT NULL, PRIMARY KEY(plot_id, year));
                CREATE TABLE IF NOT EXISTS deferred (plot_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS review_notes (plot_id TEXT PRIMARY KEY, note TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS releases (
                    release_id TEXT PRIMARY KEY, selection_key TEXT UNIQUE NOT NULL, published_at TEXT NOT NULL,
                    selected_count INTEGER NOT NULL, held_count INTEGER NOT NULL);
            ''')

    def connect(self):
        db = sqlite3.connect(self.db, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def check_plot(self, plot):
        if plot not in self.plots:
            raise EditorError('Parcel is outside the switcher reviewer.', 404)

    @staticmethod
    def _rows(db, plot=None):
        if plot is not None:
            rows = db.execute(HEADS + ' WHERE r.plot_id = ? ORDER BY year', (plot,))
        else:
            rows = db.execute(HEADS + ' WHERE r.version > coalesce(p.version, 0) ORDER BY plot_id, year')
        return [dict(row) for row in rows]

    def load(self, plot=None):
        if plot is not None:
            self.check_plot(plot)
        with closing(self.connect()) as db:
            return {'labels': self._rows(db, plot), **({'plot_id': plot} if plot is not None else {})}

    def batch(self):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN')
            saved = {(r['plot_id'], r['year']): r['state'] for r in db.execute(HEADS)}
            deferred = {r[0] for r in db.execute('SELECT plot_id FROM deferred')}
        plots = []
        for pid, plot in self.first.items():
            years = (plot['onset'] - 1, plot['onset'])
            plots.append({**plot, 'model': [self.valid[pid, y] for y in years],
                          'human': [saved.get((pid, y)) for y in years], 'deferred': pid in deferred})
        return {'plots': plots, 'pageSize': BATCH_SIZE}

    def defer(self, plot, deferred, note=None):
        if not isinstance(plot, str) or plot not in self.first or type(deferred) is not bool:
            raise EditorError('Choose a first-year plot to include or set aside.')
        with closing(self.connect()) as db, db:
            if deferred:
                db.execute('INSERT OR IGNORE INTO deferred VALUES (?)', (plot,))
            else:
                db.execute('DELETE FROM deferred WHERE plot_id=?', (plot,))
            if note is not None:
                db.execute('INSERT OR REPLACE INTO review_notes VALUES (?, ?)', (plot, note))
        return {'deferred': deferred}

    def annual(self, plot):
        if plot not in self.first:
            raise EditorError('Choose a first-year switcher plot.', 404)
        with closing(self.connect()) as db, db:
            db.execute('BEGIN')
            note = db.execute('SELECT note FROM review_notes WHERE plot_id=?', (plot,)).fetchone()
            return {'plot': self.first[plot], 'note': note[0] if note else '',
                    'model': [self.valid[plot, y] for y in YEARS], 'labels': self._rows(db, plot)}

    def approve(self, page, items):
        if type(page) is not int or not 0 <= page * BATCH_SIZE < len(self.first):
            raise EditorError('Choose a batch from the first-year roster.')
        ids = list(self.first)[page * BATCH_SIZE:(page + 1) * BATCH_SIZE]
        if not isinstance(items, list) or not 1 <= len(items) <= 2 * len(ids):
            raise EditorError('Choose comparison years on this page.')
        seen = set()
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            for item in items:
                if not isinstance(item, dict):
                    raise EditorError('Invalid comparison year.')
                plot, year, state = item.get('plot_id'), item.get('year'), item.get('state')
                if plot not in ids or type(year) is not int or (plot, year) in seen:
                    raise EditorError('Choose unique comparison years on this page.')
                onset = self.first[plot]['onset']
                if year not in (onset - 1, onset) or self.valid[plot, year] != state:
                    raise EditorError('The displayed model label differs from the paper history.', 409)
                seen.add((plot, year))
                if db.execute('SELECT 1 FROM deferred WHERE plot_id=?', (plot,)).fetchone():
                    raise EditorError('A plot was set aside. Reload this batch before approving.', 409)
                head = db.execute('SELECT state FROM revisions WHERE plot_id=? AND year=? ORDER BY version DESC LIMIT 1',
                                  (plot, year)).fetchone()
                if head:
                    if head['state'] != state:
                        raise EditorError('A label was corrected. Reload this batch before approving.', 409)
                    continue
                db.execute('INSERT INTO revisions VALUES (?, ?, 1, ?, ?, ?, ?)',
                           (plot, year, state, state, '', now()))
        return {'plots': len({plot for plot, _ in seen}), 'years': len(seen)}

    def save(self, plot, labels, *, full_history=False):
        self.check_plot(plot)
        if full_history:
            if plot not in self.first or not isinstance(labels, list) or len(labels) != len(YEARS):
                raise EditorError('Review all sixteen years for this first-year plot.')
        elif not isinstance(labels, list) or not 1 <= len(labels) <= 2:
            raise EditorError('Select one or both comparison years.')
        seen = set()
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            for item in labels:
                if not isinstance(item, dict) or set(item) - {'year', 'state', 'note', 'version'}:
                    raise EditorError('Invalid correction fields.')
                year, state, version = item.get('year'), item.get('state'), item.get('version')
                note = item.get('note', '')
                if type(year) is not int or (plot, year) not in self.valid or year in seen:
                    raise EditorError('Select unique parcel comparison years.')
                if not full_history and plot in self.first and year not in (self.first[plot]['onset'] - 1, self.first[plot]['onset']):
                    raise EditorError('Select one of the two comparison years.')
                if state not in STATES or not isinstance(note, str) or len(note) > 2000:
                    raise EditorError('Choose a supported site state and a note under 2,001 characters.')
                if type(version) is not int or not 0 <= version < 2**63:
                    raise EditorError('Invalid draft version.')
                seen.add(year)
                current = db.execute('SELECT * FROM revisions WHERE plot_id=? AND year=? ORDER BY version DESC LIMIT 1',
                                     (plot, year)).fetchone()
                if current and current['state'] == state and current['note'] == note and version in (current['version'], current['version'] - 1):
                    continue  # A repeated save after the response was lost.
                if version != (current['version'] if current else 0):
                    raise EditorError('A newer draft exists. Reload this parcel before saving.', 409)
                db.execute('INSERT INTO revisions VALUES (?, ?, ?, ?, ?, ?, ?)',
                           (plot, year, version + 1, state, self.valid[plot, year], note, now()))
            if full_history:
                db.execute('DELETE FROM deferred WHERE plot_id=?', (plot,))
            return {'plot_id': plot, 'labels': self._rows(db, plot)}

    def publish(self, items):
        if not isinstance(items, list) or not items or len(items) > len(self.valid):
            raise EditorError('Choose saved drafts to publish.')
        requested = {}
        for item in items:
            if not isinstance(item, dict) or set(item) != {'plot_id', 'year', 'version'}:
                raise EditorError('Invalid publication fields.')
            plot, year, version = item['plot_id'], item['year'], item['version']
            if not isinstance(plot, str) or type(year) is not int or type(version) is not int:
                raise EditorError('Invalid draft selected for publication.')
            key = (plot, year)
            if key not in self.valid or key in requested or not 0 < version < 2**63:
                raise EditorError('Invalid draft selected for publication.')
            requested[key] = version
        selection = sorted((plot, year, version) for (plot, year), version in requested.items())
        selection_key = hashlib.sha256(json.dumps(selection).encode()).hexdigest()
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT * FROM releases WHERE selection_key=?', (selection_key,)).fetchone()
            if existing:
                return self.publication_result(existing['release_id'], existing['selected_count'], existing['held_count'])
            pending = {(r['plot_id'], r['year']): r['version'] for r in self._rows(db)}
            if any(pending.get(key) != version for key, version in requested.items()):
                raise EditorError('Drafts changed. Review the current drafts before publishing.', 409)
            release_root = self.directory / 'releases'
            release_root.mkdir(exist_ok=True)
            previous = db.execute('SELECT release_id FROM releases ORDER BY rowid DESC LIMIT 1').fetchone()
            ancestry = previous['release_id'] if previous else 'base'
            release_id = 'human-' + hashlib.sha256((selection_key + ancestry).encode()).hexdigest()[:24]
            destination = release_root / release_id
            stamp = now()
            # A crashed commit can leave a completed directory. Its original timestamp makes a retry deterministic.
            if destination.exists():
                stamp = (destination / 'published_at.txt').read_text(encoding='utf-8')
            db.executemany('INSERT OR REPLACE INTO published VALUES (?,?,?,?)',
                           [(plot, year, version, stamp) for plot, year, version in selection])
            rows = db.execute('''SELECT r.*, p.published_at FROM revisions r
                                 JOIN published p USING (plot_id, year, version) ORDER BY plot_id, year''')
            with tempfile.TemporaryDirectory(dir=release_root, prefix='.staging-') as staging:
                batch = Path(staging) / 'batch'
                batch.mkdir()
                snapshot = batch / 'labels.csv'
                with snapshot.open('w', encoding='utf-8', newline='') as handle:
                    writer = csv.DictWriter(handle, fieldnames=SNAPSHOT_COLUMNS, extrasaction='ignore')
                    writer.writeheader()
                    writer.writerows(dict(row) for row in rows)
                if destination.exists():
                    if (destination / snapshot.name).read_bytes() != snapshot.read_bytes():
                        raise EditorError('The existing release differs from this snapshot. Contact the project owner.', 409)
                    # Verify the existing model receipt and checksums on a crash-recovery retry.
                    receipt = self.materialize(snapshot, destination / 'model')
                    model = destination / 'model'
                else:
                    model = batch / 'model'
                    receipt = self.materialize(snapshot, model)
                    (batch / 'published_at.txt').write_text(stamp, encoding='utf-8')
                held_count = 0
                if receipt['held_reviews']:
                    import pandas as pd
                    held = pd.read_parquet(model / 'held_reviews.parquet', columns=['plot_id', 'year'])
                    held_count = len(requested.keys() & set(held.itertuples(index=False, name=None)))
                if not destination.exists():
                    os.replace(batch, destination)
            db.execute('INSERT INTO releases VALUES (?, ?, ?, ?, ?)',
                       (release_id, selection_key, stamp, len(requested), held_count))
            return self.publication_result(release_id, len(requested), held_count)

    @staticmethod
    def publication_result(release_id, count, held_count):
        return {'release_id': release_id, 'count': count, 'held_count': held_count, 'included_count': count - held_count}
