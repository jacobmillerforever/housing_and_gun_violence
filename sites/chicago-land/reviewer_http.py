"""Owner session and JSON endpoints, mounted only on the opt-in loopback preview."""
import hashlib
import hmac
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
import json
import logging
import os
from pathlib import Path
import re
import secrets
from urllib.parse import urlsplit
import webbrowser

from reviewer_store import DraftStore, EditorError, PRIVATE, ROOT, STATES, review_years


def matches(provided, expected):
    return isinstance(provided, str) and provided.isascii() and secrets.compare_digest(provided, expected)


def challenge_response(key, challenge):
    return hmac.new(key.encode('ascii'), challenge.encode('ascii'), hashlib.sha256).hexdigest()


def open_launcher(directory):
    launcher = directory / 'Open label editor.html'
    if not webbrowser.open(launcher.resolve().as_uri()):
        print(f'Open the private reviewer launcher at {launcher}', flush=True)


def reopen_if_running(directory, port):
    """Authenticate the listening process with a fresh challenge before opening a private link."""
    launcher = directory / 'Open label editor.html'
    connection = HTTPConnection('127.0.0.1', port, timeout=3)
    try:
        match = re.search(rf'http://127\.0\.0\.1:{port}/__editor/start#([A-Za-z0-9_-]{{43}})',
                          launcher.read_text(encoding='utf-8'))
        if not match:
            return False
        challenge = secrets.token_hex(32)
        connection.request('HEAD', '/__editor/instance?' + challenge, headers={'Connection': 'close'})
        response = connection.getresponse()
        if response.status != 200 or not matches(response.getheader('X-Reviewer-Proof'), challenge_response(match[1], challenge)):
            return False
    except (OSError, ValueError, HTTPException):
        return False
    finally:
        connection.close()
    open_launcher(directory)
    return True


class OwnerEditor:
    def __init__(self, store, port):
        self.store = store
        self.port = port
        self.key = secrets.token_urlsafe(32)
        self.session = secrets.token_urlsafe(32)
        self.csrf = secrets.token_urlsafe(32)
        self.cookie = f'localReview{port}'
        self.fingerprint = hashlib.sha256(self.key.encode('ascii')).hexdigest()[:24]

    @classmethod
    def start(cls, site, directory, port):
        directory = (directory or PRIVATE).resolve()
        website = Path(__file__).resolve().parent
        for public in {site, website / 'dist', website / '.firebase-citywide/dist', website / '.firebase-release/dist'}:
            if directory.is_relative_to(public.resolve()):
                raise ValueError('Choose a private directory outside all website distributions.')
        roster = json.loads((site / 'assets/switchers.json').read_bytes())['plots']
        allowed = review_years(roster, ROOT / 'paper/replication/data/plot_histories.csv')
        editor = cls(DraftStore(directory, allowed, roster=roster), port)
        editor.write_launcher()
        return editor

    def write_launcher(self):
        # The fragment never travels in HTTP request URLs, referrers or normal request logs.
        target = f'http://127.0.0.1:{self.port}/__editor/start#{self.key}'
        html = f'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="referrer" content="no-referrer"><title>Open the private label reviewer</title>
<meta http-equiv="refresh" content="0;url={target}">
<a href="{target}" rel="noreferrer">Open the private label reviewer</a></html>'''
        launcher = self.store.directory / 'Open label editor.html'
        temporary = self.store.directory / ('.launcher-' + secrets.token_hex(8))
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as handle:
            handle.write(html)
        os.replace(temporary, launcher)

    def authorized(self, handler):
        cookies = SimpleCookie()
        try:
            cookies.load(handler.headers.get('Cookie', ''))
        except CookieError:
            return False
        cookie = cookies.get(self.cookie)
        return cookie is not None and matches(cookie.value, self.session)

    @staticmethod
    def send(handler, status, body, content_type='application/json', headers=()):
        if content_type == 'application/json':
            body = json.dumps(body, ensure_ascii=True, allow_nan=False)
        encoded = body.encode('utf-8')
        handler.send_response(status)
        handler.send_header('Content-Type', content_type + '; charset=utf-8')
        handler.send_header('Content-Length', str(len(encoded)))
        handler.send_header('Cache-Control', 'private, no-store')
        handler.send_header('Referrer-Policy', 'no-referrer')
        handler.send_header('X-Content-Type-Options', 'nosniff')
        for key, value in headers:
            handler.send_header(key, value)
        handler.end_headers()
        if handler.command != 'HEAD':
            handler.wfile.write(encoded)

    def start_page(self, handler):
        nonce = secrets.token_urlsafe(20)
        html = '''<!doctype html><html lang="en"><meta charset="utf-8"><title>Private label reviewer</title>
<p id="status" role="status">Opening the private label reviewer…</p>
<script nonce="NONCE">(async () => {
  const key = location.hash.slice(1);
  history.replaceState(null, '', location.pathname);
  const status = document.getElementById('status');
  try {
    const response = await fetch('/__editor/unlock', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({key})});
    if (response.ok) location.replace('/batch-review.html');
    else status.textContent = 'Open the private label editor launcher on this computer to sign in.';
  } catch { status.textContent = 'The local reviewer is unavailable. Reopen the private launcher.'; }
})();</script></html>'''.replace('NONCE', nonce)
        self.send(handler, 200, html, 'text/html', [('X-Reviewer-Instance', self.fingerprint),
                  ('Content-Security-Policy', f"default-src 'none'; script-src 'nonce-{nonce}'; connect-src 'self'; frame-ancestors 'none'")])

    def read_json(self, handler, limit):
        host = handler.headers.get('Host')  # AtlasPreview checks the host and port before dispatch.
        if handler.headers.get_all('Origin') != [f'http://{host}']:
            raise EditorError('Open the reviewer on its local address.', 403)
        if handler.headers.get_content_type() != 'application/json' or handler.headers.get('Transfer-Encoding'):
            raise EditorError('JSON with a declared length is required.', 415)
        lengths = handler.headers.get_all('Content-Length', [])
        if len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,9}', lengths[0]) or int(lengths[0]) > limit:
            raise EditorError('Invalid request size.', 413)
        try:
            handler.body_consumed = True
            data = json.loads(handler.rfile.read(int(lengths[0])).decode('utf-8'))
        except (ValueError, RecursionError):
            raise EditorError('Invalid JSON.') from None
        if not isinstance(data, dict):
            raise EditorError('Invalid JSON object.')
        return data

    def dispatch(self, handler):
        try:
            url = urlsplit(handler.path)
            path = url.path
            post = handler.command == 'POST'
            if not post and path == '/__editor/instance' and re.fullmatch('[0-9a-f]{64}', url.query):
                return self.send(handler, 200, {}, headers=[('X-Reviewer-Proof', challenge_response(self.key, url.query))])
            if not post and path == '/__editor/start':
                return self.start_page(handler)
            if post and path == '/__editor/unlock':
                data = self.read_json(handler, 512)
                if not matches(data.get('key'), self.key):
                    raise EditorError('Use your private launcher to open the reviewer.', 403)
                return self.send(handler, 200, {'editor': True}, headers=[('Set-Cookie',
                                 f'{self.cookie}={self.session}; Path=/__editor/; HttpOnly; SameSite=Strict')])
            signed_in = self.authorized(handler)
            if not post and path == '/__editor/session':
                return self.send(handler, 200, {'editor': True, 'csrfToken': self.csrf, 'labels': STATES}
                                 if signed_in else {'editor': False})
            if not signed_in or (post and not matches(handler.headers.get('X-Editor-CSRF'), self.csrf)):
                raise EditorError('Open the private launcher to edit labels.', 403)
            plot = re.fullmatch(r'/__editor/plots/(plot_[a-z0-9]{20})', path)
            annual = re.fullmatch(r'/__editor/annual/(plot_[a-z0-9]{20})', path)
            if not post and path == '/__editor/drafts':
                result = self.store.load()
            elif not post and path == '/__editor/batch':
                result = self.store.batch()
            elif post and path == '/__editor/defer':
                data = self.read_json(handler, 512)
                result = self.store.defer(data.get('plot_id'), data.get('deferred'))
            elif post and path == '/__editor/approve':
                data = self.read_json(handler, 4096)
                result = self.store.approve(data.get('page'), data.get('items'))
            elif annual and not post:
                result = self.store.annual(annual[1])
            elif annual and post:
                result = self.store.save(annual[1], self.read_json(handler, 262144).get('labels'), full_history=True)
            elif not post and plot:
                result = self.store.load(plot[1])
            elif post and plot:
                result = self.store.save(plot[1], self.read_json(handler, 32768).get('labels'))
            elif post and path == '/__editor/publish':
                result = self.store.publish(self.read_json(handler, 1048576).get('items'))
            else:
                raise EditorError('Unknown reviewer endpoint.', 404)
            self.send(handler, 200, result)
        except EditorError as error:
            handler.discard_unread_body()
            handler.close_connection = True
            self.send(handler, error.status, {'error': str(error)}, headers=[('Connection', 'close')])
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception:
            logging.exception('Local reviewer operation failed')
            handler.close_connection = True
            self.send(handler, 503, {'error': 'The operation could not finish. Your saved drafts are available to retry.'},
                      headers=[('Connection', 'close')])
