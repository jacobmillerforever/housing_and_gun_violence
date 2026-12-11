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


def review_years(switchers, histories):
    """Use the actual parcel's onset and the original annual panel to anchor every edit."""
    with switchers.open(encoding='utf-8') as handle:
        onset = {row['id']: row['onset'] for row in json.load(handle)['plots']}
    valid = {}
    with histories.open(encoding='utf-8', newline='') as handle:
        for row in csv.DictReader(handle):
            year = onset.get(row['plot_id'])
            if year is not None:
                for selected in (year - 1, year):
                    state = row[str(selected)]
                    if state not in STATES:
                        raise ValueError(f"Unexpected panel label for {row['plot_id']} in {selected}")
                    valid[row['plot_id'], selected] = state
    if len(valid) != len(onset) * 2:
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
    def __init__(self, directory, valid, materialize=materialize_model):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = self.directory / 'review.sqlite3'
        self.valid = valid
        self.plots = {plot for plot, year in valid}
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

    def save(self, plot, labels):
        self.check_plot(plot)
        if not isinstance(labels, list) or not 1 <= len(labels) <= 2:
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
