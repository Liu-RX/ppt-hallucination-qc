"""Serper discovery and Jina page reading using the existing server protocol."""
import json
import os
import hashlib
from pathlib import Path
import time
import urllib.request
import uuid


class SharedReaderFailure(Exception):
    def __init__(self, error_type):
        self.error_type = error_type


class WebServices:
    def __init__(self, config, folder, cache_folder=None):
        self.config = config
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.cache_folder = Path(cache_folder) if cache_folder else None
        if self.cache_folder:
            self.cache_folder.mkdir(parents=True, exist_ok=True)

    def _cache_path(self, url):
        return self.cache_folder / (hashlib.sha256(url.encode()).hexdigest() + '.json')

    def _cached_page(self, path, url):
        try:
            obj = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            return None
        if (not isinstance(obj, dict) or obj.get('version') != 1 or obj.get('url') != url
                or not isinstance(obj.get('text'), str) or not obj['text'].strip()):
            return None
        return obj

    def _save_cached_page(self, path, obj):
        temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            temporary.write_text(json.dumps(obj, ensure_ascii=False), encoding='utf-8')
            temporary.replace(path)
        finally:
            if temporary.exists():
                temporary.unlink()

    def _reader_lock(self, path, timeout):
        """Return an owned lock token or the failure from the observed request wave."""
        lock = path.with_suffix('.lock')
        failure = path.with_suffix('.failure')
        token = uuid.uuid4().hex
        # The owner and its provider request share the same timeout. Give it a
        # short grace period to publish success/failure instead of starting a
        # second request wave at the exact timeout boundary.
        deadline = time.monotonic() + timeout + 5
        observed = None
        while True:
            if observed and not lock.exists():
                if path.exists():
                    return None, None, None
                try:
                    failed = json.loads(failure.read_text())
                    if failed.get('token') == observed and isinstance(failed.get('error'), str):
                        return None, None, failed['error']
                except (OSError, json.JSONDecodeError):
                    pass
                observed = None
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, token.encode())
                os.close(fd)
                try:
                    failure.unlink()
                except FileNotFoundError:
                    pass
                return lock, token, None
            except FileExistsError:
                if path.exists():
                    return None, None, None
                try:
                    observed = lock.read_text()
                    if time.time() - lock.stat().st_mtime > max(30, timeout * 2):
                        lock.unlink()
                        observed = None
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() >= deadline:
                    return None, None, None
                time.sleep(0.05)

    @staticmethod
    def _record_failure(path, token, error_type):
        failure = path.with_suffix('.failure')
        temporary = failure.with_name(failure.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            temporary.write_text(json.dumps({'token': token, 'error': error_type, 'at': time.time()}))
            temporary.replace(failure)
        finally:
            if temporary.exists():
                temporary.unlink()

    @staticmethod
    def _release_lock(lock, token):
        if not lock:
            return
        try:
            if lock.read_text() == token:
                lock.unlink()
        except FileNotFoundError:
            pass

    def invoke(self, name, args):
        service = self.config['search' if name == 'web_search' else 'reader']
        key = os.environ.get(service.get('api_key_env', ''), '')
        payload = {'q': args['query'], 'num': 5} if name == 'web_search' else {'url': args['url']}
        event = {'tool': name, 'arguments': args, 'started': time.time(), 'provider_request': False}
        ident = uuid.uuid4().hex
        cache_path = self._cache_path(args['url']) if name == 'web_open' and self.cache_folder else None
        lock = token = None
        try:
            if cache_path:
                cached = self._cached_page(cache_path, args['url'])
                if cached:
                    event.update(cache_hit=True, final_url=cached.get('final_url'), title=cached.get('title'),
                                 characters=cached.get('characters'))
                    return cached['text']
                lock, token, shared_failure = self._reader_lock(cache_path, service.get('timeout', 90))
                if shared_failure:
                    event['coalesced_failure'] = True
                    raise SharedReaderFailure(shared_failure)
                cached = self._cached_page(cache_path, args['url'])
                if cached:
                    event.update(cache_hit=True, final_url=cached.get('final_url'), title=cached.get('title'),
                                 characters=cached.get('characters'))
                    return cached['text']
            headers = {'Content-Type': 'application/json'}
            if key:
                headers['Authorization'] = 'Bearer ' + key
            request = urllib.request.Request(service['url'], data=json.dumps(payload).encode(), headers=headers)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if service.get('no_proxy', True) else urllib.request.build_opener()
            event['provider_request'] = True
            with opener.open(request, timeout=service.get('timeout', 90)) as response:
                raw = response.read(32_000_001)
            if len(raw) > 32_000_000:
                raise ValueError('provider response exceeds 32MB; incomplete acquisition, not evidence')
            (self.folder / (ident + '.response.json')).write_bytes(raw)
            obj = json.loads(raw)
            if name == 'web_search':
                if not isinstance(obj, dict) or 'organic' not in obj:
                    raise ValueError('unexpected Serper response')
                text = json.dumps({'results': [{'title': r.get('title', ''), 'url': r.get('link', ''),
                    'snippet': r.get('snippet', ''), 'date': r.get('date')} for r in (obj['organic'] or [])[:5]],
                    'discovery_only': True}, ensure_ascii=False)
            else:
                data = obj.get('data') if isinstance(obj, dict) else None
                if not isinstance(data, dict):
                    raise ValueError('unexpected Jina response')
                if isinstance(data.get('httpStatus'), int) and data['httpStatus'] >= 400:
                    raise ValueError('target page inaccessible')
                text = data.get('content')
                if not isinstance(text, str) or not text.strip():
                    raise ValueError('reader returned no page text')
                event.update(final_url=data.get('url'), title=data.get('title'), characters=len(text))
                (self.folder / (ident + '.txt')).write_text(text, encoding='utf-8')
                # Jina puts the title outside content; retain it as source metadata.
                if data.get('title'):
                    text = 'Source title: ' + str(data['title']) + '\nSource URL: ' + str(data.get('url') or args['url']) + '\n\n' + text
                if cache_path:
                    self._save_cached_page(cache_path, {'version': 1, 'url': args['url'], 'text': text,
                        'final_url': data.get('url'), 'title': data.get('title'), 'characters': len(data['content'])})
            return text
        except SharedReaderFailure as exc:
            event['error'] = exc.error_type
            raise ValueError('web service failed: ' + exc.error_type) from None
        except Exception as exc:
            # Do not expose provider response bodies or credential-bearing URLs in errors.
            event['error'] = type(exc).__name__
            if cache_path and token:
                self._record_failure(cache_path, token, type(exc).__name__)
            raise ValueError('web service failed: ' + type(exc).__name__) from None
        finally:
            self._release_lock(lock, token)
            event['elapsed'] = time.time() - event['started']
            (self.folder / (ident + '.event.json')).write_text(json.dumps(event, ensure_ascii=False, indent=2))
