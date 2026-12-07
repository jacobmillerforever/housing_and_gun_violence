import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path

def now():
    return datetime.now(timezone.utc).isoformat()

def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()

def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding='utf8')
    # Windows indexers/antivirus can briefly hold a read handle that prevents a
    # replace. The complete temporary file stays intact throughout retries.
    for attempt in range(9):
        try:
            tmp.replace(path)
            break
        except PermissionError:
            if attempt==8:raise
            time.sleep(min(1,0.05*2**attempt))

def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()[:16]

def file_info(path, root):
    return {'path':Path(path).relative_to(root).as_posix(),'bytes':Path(path).stat().st_size,'sha256':digest(path)}
