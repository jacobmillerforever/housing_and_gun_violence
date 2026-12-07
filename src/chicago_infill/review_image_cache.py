"""Verified local image bytes and reusable, generation-pinned remote ZIP readers."""
from collections import OrderedDict
from pathlib import Path
import hashlib
import os
import tempfile
import threading
import zipfile


class ReviewImageCache:
    def __init__(self, directory, memory_bytes=32*1024*1024, archive_limit=24, download_workers=4,
                 cloud_factory=None):
        self.directory = Path(directory)
        self.memory_bytes = memory_bytes
        self.archive_limit = archive_limit
        self.cloud_factory = cloud_factory
        self.memory = OrderedDict()
        self.memory_size = 0
        self.archives = OrderedDict()
        self.clouds = {}
        self.lock = threading.RLock()
        self.image_locks = [threading.Lock() for _ in range(64)]
        self.download_slots = threading.BoundedSemaphore(download_workers)

    def _remote_read(self, row):
        from cmap_training_release import GCSZip
        key = (row['bucket'], row['object'], str(row['generation']))
        with self.lock:
            entry = self.archives.get(key)
            if entry is None:
                entry = dict(lock=threading.Lock(), users=0, remote=None, archive=None)
                self.archives[key] = entry
            entry['users'] += 1
            self.archives.move_to_end(key)
            if row['bucket'] not in self.clouds:
                factory = self.cloud_factory
                if factory is None:
                    from context_local_cloud import LocalCloud
                    factory = LocalCloud
                self.clouds[row['bucket']] = factory(row['bucket'])
            cloud = self.clouds[row['bucket']]
        try:
            with entry['lock'], self.download_slots:
                if entry['archive'] is None:
                    remote = GCSZip(cloud, row['object'], row['generation'])
                    try:
                        entry['archive'] = zipfile.ZipFile(remote)
                    except Exception:
                        remote.close()
                        raise
                    entry['remote'] = remote
                return entry['archive'].read(row['member'])
        finally:
            with self.lock:
                entry['users'] -= 1
                for old_key, old in list(self.archives.items()):
                    if len(self.archives) <= self.archive_limit:
                        break
                    if old['users'] == 0:
                        self.archives.pop(old_key)
                        if old['archive']:
                            old['archive'].close()
                            old['remote'].close()

    def read(self, row):
        checksum = row['sha256']
        if len(checksum) != 64 or any(c not in '0123456789abcdef' for c in checksum):
            raise ValueError('Invalid image checksum')
        with self.image_locks[int(checksum[:8], 16) % len(self.image_locks)]:
            with self.lock:
                if checksum in self.memory:
                    self.memory.move_to_end(checksum)
                    return self.memory[checksum]
            path = self.directory / checksum[:2] / checksum
            data = path.read_bytes() if path.is_file() else None
            if data is None or hashlib.sha256(data).hexdigest() != checksum:
                data = self._remote_read(row)
                if hashlib.sha256(data).hexdigest() != checksum:
                    raise ValueError('Image identity changed')
                path.parent.mkdir(parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.image-')
                try:
                    with os.fdopen(fd, 'wb') as stream:
                        stream.write(data)
                    os.replace(temporary, path)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
            with self.lock:
                self.memory[checksum] = data
                self.memory_size += len(data)
                while self.memory_size > self.memory_bytes and self.memory:
                    _, removed = self.memory.popitem(last=False)
                    self.memory_size -= len(removed)
            return data
