"""Versioned CD2 library snapshots. The transfer database is never exported."""
import hashlib
import http.client
import io
import json
import os
import re
import time
from urllib.parse import urlsplit

from . import archive, archive_move, cd2_pb2 as pb

FOLDER = ['链接解析下载器', '元数据']
LIMIT = 32 * 1024**2
KEYS = ('platform', 'title', 'author', 'original_title', 'original_author', 'uid', 'work',
        'cid', 'part', 'quality', 'burned')
MEDIA = ('dur', 'rate', 'ac', 'vc', 'fps', 'hdr', 'w', 'h', 'subtitle', 'cover', 'tracks')
SOURCE = ('pub', 'date', 'dur', 'desc', 'tags', 'views', 'likes', 'w', 'h', 'fps', 'vc', 'ac', 'hdr')


def select(obj, keys):
    return {k: obj[k] for k in keys if k in obj}


def snapshot(rows, url, scope):
    from .cd2 import DONE
    items = {}
    for j in rows:
        if (j['url'] != url or j.get('scope') != scope or j.get('root') != '/'
                or j['state'] != DONE or j.get('superseded') or not archive.inside(j['dest'])
                or not re.fullmatch('[a-f0-9]{40}', j.get('sha1') or '')):
            continue
        meta = j.get('archive', {})
        items[j['dest']] = dict(path=j['dest'], size=j['identity'][2], sha1=j['sha1'],
                                video=select(meta, KEYS), source=select(meta.get('source', {}), SOURCE),
                                media=select(j.get('media', {}), MEDIA))
    data = dict(schema=1, files=[items[p] for p in sorted(items)])
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def local_folder(queue, url, scope):
    key = hashlib.sha256(json.dumps([url, scope]).encode()).hexdigest()[:24]
    return queue.path.parent / 'metadata' / key


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_bytes(data)
    tmp.replace(path)


def read(path, default=b''):
    return path.read_bytes() if path.is_file() else default


def sync(queue, url, scope, stop, *, force=False):
    from .cd2 import Client, DONE, Problem, join
    folder = local_folder(queue, url, scope)
    path = folder / 'videos.json'
    data = snapshot(queue.rows(), url, scope)
    if read(path) != data:
        write(path, data)
    if not queue.settings.cd2_sync_metadata:
        return '仅保存本地清单'
    if not json.loads(data)['files']:
        return '等待视频验证完成'
    if len(data) > LIMIT:
        return '清单超过 32 MiB，暂停同步'
    latest = data
    pending = folder / 'pending.json'
    data = read(pending, latest)
    digest = hashlib.sha1(data).hexdigest()
    marker = folder / 'uploaded.sha1'
    old = read(marker).decode('ascii')
    if old == digest and not force:
        if pending.exists():
            pending.unlink()
        name = 'videos-' + read(folder / 'device').decode('ascii') + '.json'
        return f'上次已同步 · {name}' if latest == data else '等待下一批清单同步'
    if not force and time.monotonic() < queue.next_manifest:
        seconds = int(queue.next_manifest - time.monotonic()) + 1
        return f'等待核验或同步 · 约 {seconds} 秒后重试'
    queue.next_manifest = time.monotonic() + 600
    device = folder / 'device'
    if not device.exists():
        write(device, os.urandom(12).hex().encode())
    name = 'videos-' + device.read_text('ascii') + '.json'
    if not re.fullmatch(r'videos-[a-f0-9]{24}\.json', name):
        raise Problem('清单设备编号异常')
    dest = join('/', *FOLDER, name)
    staged = join('/', *archive_move.STAGE, name)
    client = Client(url)
    try:
        archive_move.guard(client, scope, stop)
        previous = archive_move.lookup(client, scope, dest)
        expected = dict(dest=dest, scope=scope, identity=[0, 0, len(data), 0], sha1=digest)
        if previous and archive_move.fingerprint(previous)[2] == digest:
            if client.verify(expected)[0] != DONE:
                queue.next_manifest = time.monotonic() + 15
                return '清单等待云端核验'
        else:
            if previous and archive_move.fingerprint(previous)[2] != old:
                raise Problem('云端清单已被其他程序修改，未覆盖')
            if not previous:
                client.prepare('/', FOLDER, name, scope)
            stage = archive_move.lookup(client, scope, staged)
            if not stage:
                parent = client.prepare('/', archive_move.STAGE, name, scope)
                archive_move.guard(client, scope, stop)
                write(pending, data)
                client.send(parent, name, io.BytesIO(data), len(data), lambda _: None)
            # A prior batch may still be staged after a restart. Only publish our recorded data.
            if client.verify(dict(expected, dest=staged))[0] != DONE:
                queue.next_manifest = time.monotonic() + 15
                return '清单等待中转核验'
            current = archive_move.lookup(client, scope, dest)
            if (current and archive_move.fingerprint(current)[2] != old) or bool(current) != bool(previous):
                raise Problem('云端清单发生变化，未覆盖')
            policy = pb.MoveFileRequest.Overwrite if previous else pb.MoveFileRequest.Skip
            archive_move.move(client, scope, staged, join('/', *FOLDER), policy, stop)
            if client.verify(expected)[0] != DONE:
                queue.next_manifest = time.monotonic() + 15
                return '清单等待云端核验'
        write(marker, digest.encode())
        if pending.exists():
            pending.unlink()
        return f'清单已同步并验证 · {name}' if latest == data else '等待下一批清单同步'
    finally:
        client.channel.close()


def fetch(url, client, path, remote):
    """Get the CD2 proxy response only. Never follow redirects or log signed URLs."""
    from .cd2 import Problem, endpoint
    _, size, digest = archive_move.fingerprint(remote)
    if size > LIMIT:
        raise Problem('远程清单过大')
    result = client.call('GetDownloadUrlPath', pb.GetDownloadUrlPathRequest(path=path), pb.DownloadUrlPathInfo)
    scheme, host = endpoint(url)
    route = result.downloadUrlPath.replace('{SCHEME}', scheme).replace('{HOST}', host).replace('{PREVIEW}', 'false')
    if not route.startswith('/') or route.startswith('//') or urlsplit(route).netloc:
        raise Problem('CD2 未提供同源清单读取路径')
    conn = (http.client.HTTPSConnection if scheme == 'https' else http.client.HTTPConnection)(host, timeout=25)
    try:
        conn.request('GET', route)
        response = conn.getresponse()
        if response.status != 200:
            raise Problem('无法从 CD2 读取清单，请检查读取权限')
        data = response.read(size + 1)
    finally:
        conn.close()
    if len(data) != size or hashlib.sha1(data).hexdigest() != digest:
        raise Problem('清单内容校验失败')
    doc = json.loads(data)
    if not isinstance(doc, dict) or doc.get('schema') != 1 or not isinstance(doc.get('files'), list):
        raise Problem('不支持的清单版本')
    for record in doc['files']:
        if (not isinstance(record, dict) or not isinstance(record.get('path'), str)
                or not archive.inside(record['path']) or type(record.get('size')) is not int
                or record['size'] <= 0 or not re.fullmatch('[a-f0-9]{40}', str(record.get('sha1')))):
            raise Problem('清单包含无效记录')
    return data


def pull(queue, url, scope, stop):
    from .cd2 import Client, Problem, join
    client = Client(url)
    count = 0
    try:
        archive_move.guard(client, scope, stop)
        for f in client.files(join('/', *FOLDER)):
            if not re.fullmatch(r'videos-[a-f0-9]{24}\.json', f.name):
                continue
            path = join('/', *FOLDER, f.name)
            if f.fullPathName not in (scope + path, path):
                continue
            cache = local_folder(queue, url, scope) / 'remote' / f.name
            if hashlib.sha1(read(cache)).hexdigest() != archive_move.fingerprint(f)[2]:
                if stop.wait(2):
                    raise Problem('已暂停清单读取')
                archive_move.guard(client, scope, stop)
                write(cache, fetch(url, client, path, f))
            count += 1
        return f'已核对 {count} 份云端清单'
    finally:
        client.channel.close()


def hints(queue, url, scope):
    """Cloud metadata may provide candidates only. Never trust it as verification or local ownership."""
    folder = local_folder(queue, url, scope) / 'remote'
    for path in folder.glob('videos-*.json'):
        try:
            yield from json.loads(path.read_bytes())['files']
        except (OSError, ValueError, KeyError, TypeError):
            continue
