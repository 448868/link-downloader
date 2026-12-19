"""Scoped discovery, video archiving and opt-in local retention."""
import re
from pathlib import Path

from . import archive, archive_move, manifest


def scan(queue, client, scope, stop):
    """Rebuild a local hint list. Never enumerate token siblings or follow returned paths."""
    from .cd2 import Problem, join
    if not scope or stop.is_set() or client.scoped_root() != scope:
        raise Problem('令牌根目录已变化')
    pending = [archive.BASE]
    seen, files = set(), []
    while pending:
        parent = pending.pop()
        if parent in seen:
            continue
        if (seen and stop.wait(2)) or stop.is_set():
            raise Problem('索引已停止，保留上次结果')
        if len(seen) >= 2000:
            raise Problem('目录过多，本次停止索引')
        seen.add(parent)
        for f in client.files(parent):
            try:
                path = join(parent, f.name)
            except Problem:
                continue
            if not archive.inside(path) or f.fullPathName not in (path, scope + path):
                continue
            if f.isDirectory:
                if path.count('/') < 9:
                    pending.append(path)
                continue
            sha = f.fileHashes.get(2, '').strip().lower()
            if f.isCloudFile and not f.isLocal and f.size > 0 and re.fullmatch('[a-f0-9]{40}', sha):
                files.append([f.size, sha, path])
    if stop.is_set() or client.scoped_root() != scope:
        raise Problem('令牌已变化或队列已暂停')
    return files


def candidates(queue, j, digest):
    if j.get('relocating'):
        yield j['relocating']
        yield j['relocating'].rsplit('/', 1)[0] + '/' + j['planned'].rsplit('/', 1)[1]
    for old in queue.rows():
        if (old['url'] == j['url'] and old.get('scope') == j['scope'] and old['root'] == '/'
                and old['identity'][2] == j['identity'][2] and old.get('sha1') == digest
                and archive.inside(old['dest'])):
            yield old['dest']
    for record in manifest.hints(queue, j['url'], j['scope']):
        if (record.get('size') == j['identity'][2] and record.get('sha1') == digest
                and archive.inside(record.get('path', ''))):
            yield record['path']
    index = queue.index
    if (index.get('url'), index.get('scope')) == (j['url'], j['scope']):
        for size, sha, path in index.get('files', []):
            if size == j['identity'][2] and sha == digest and archive.inside(path):
                yield path


def plan(queue, j, src, stop):
    from .cd2 import Problem, DirectoryMissing, join, DONE
    from .library_ui import probe
    client = queue.client
    scope = j['scope']
    if not scope or client.scoped_root() != scope or j['root'] != '/':
        raise Problem('请先核对令牌根目录')
    queue.update(j, note='正在计算 SHA-1 并核对视频分区')
    digest = archive.digest_of(src, stop)
    meta = j['archive']
    parts = archive.folder(meta, queue.rows(), j['url'], scope)
    if meta['uid'] and queue.index.get('url') == j['url'] and queue.index.get('scope') == scope:
        prefix = join('/', *parts[:3]) + '/'
        suffix = ' [UID-' + meta['uid'] + ']'
        folders = {p[len(prefix):].split('/')[0] for _, _, p in queue.index.get('files', [])
                   if archive.inside(p) and p.startswith(prefix) and '/' in p[len(prefix):]
                   and p[len(prefix):].split('/')[0].endswith(suffix)}
        if len(folders) == 1:
            parts[-1] = folders.pop()
    media = {}
    if j['primary']:
        media = probe(j['path'])
        if meta.get('layout') and meta.get('stem'):
            parts = meta['layout']
            name = meta['stem'] + j['tail']
        else:
            name = archive.filename(meta, media, digest, j['tail'])
    else:
        main = next((r for r in queue.rows() if r.get('bundle_id') == j['bundle_id'] and r.get('primary')
                     and r['url'] == j['url'] and r.get('scope') == scope), None)
        if not main or not main.get('started') or not archive.inside(main['dest']):
            raise Problem('主视频尚未归档，请先核对主视频再重试附件')
        parts = main['dest'].split('/')[1:-1]
        name = Path(main['dest']).stem + j['tail']
    target = join('/', *parts, name)
    if not archive.inside(target):
        raise Problem('超出视频工作区')
    queue.update(j, dest=target, parts=parts, planned=target, media=media, sha1=digest, replace_old=None)
    paths = [target]
    if j['primary'] or j.get('relocating'):
        paths.extend(dict.fromkeys(p for p in candidates(queue, j, digest)
                                   if p != target and Path(p).suffix.lower() == Path(target).suffix.lower()))
    for i, path in enumerate(paths):
        if stop.is_set() or (i > 0 and stop.wait(2)):
            raise InterruptedError
        parent = path.rsplit('/', 1)[0]
        try:
            files = client.files(join(parent))
        except DirectoryMissing:
            continue
        exact = [f for f in files if f.fullPathName in (path, scope + path)]
        if len(exact) == 1 and archive.matches(exact[0], path, scope, j['identity'][2], digest):
            check = dict(j, dest=path)
            if client.scoped_root() != scope or client.verify(check)[0] != DONE:
                raise Problem('云端已有匹配文件，暂不能确认传输已完成，请稍后重试')
            if path != target:
                queue.update(j, original=j.get('original') or path)
                archive_move.normalize(queue, j, path, target, stop)
            queue.update(j, dest=target, parts=parts, started=True, state=DONE, relocating=None,
                         reused=True, note='已在云端归档 · 未重复上传' if j.get('original')
                         else '云端已存在 · 已核对 SHA-1，跳过上传')
            return True
        if i == 0 and exact:
            if len(exact) != 1 or j.get('relocating'):
                raise Problem('目标冲突，暂停自动整理')
            old = archive_move.fingerprint(exact[0])
            if old[2] == digest:
                raise Problem('云端大小与指纹矛盾，暂停覆盖')
            old_job = dict(j, identity=[0, 0, old[1], 0], sha1=old[2])
            if client.verify(old_job)[0] != DONE:
                raise Problem('旧版本仍有传输任务，稍后重试')
            staging = archive_move.STAGE
            queue.update(j, replace_old=old, parts=staging, dest=join('/', *staging, name),
                         note='将先验证中转文件，再覆盖同名旧版')
            return False
    if j.get('relocating'):
        raise Problem('未能定位正在整理的原件，请刷新索引后重试')
    return False


def delete_verified(src):
    # Mark exactly the handle that was locked and hashed, never reopen the path for deletion.
    import ctypes
    import msvcrt
    disposition = ctypes.c_ubyte(1)
    mark = ctypes.WinDLL('kernel32', use_last_error=True).SetFileInformationByHandle
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(src.fileno()))
    if not mark(handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
        raise ctypes.WinError(ctypes.get_last_error())


def trim(queue, client, url, scope, stop):
    from .cd2 import DONE, Problem, locked, identity
    settings = queue.settings

    def enabled():
        return (settings and settings.cd2_delete_over_limit is True and not stop.is_set()
                and settings.cloud_service == 'cd2' and settings.cd2_url == url
                and settings.cd2_scope == scope and scope and scope != '/'
                and type(settings.cd2_limit_gib) is int and 1 <= settings.cd2_limit_gib <= 65536)

    if not enabled() or not settings.download_dir:
        return
    root = settings.download_dir
    rows = queue.rows()
    items = list(archive.managed(rows, url, scope, root))
    total = sum(j['identity'][2] for j in items)
    for j in items:
        if not enabled() or total <= settings.cd2_limit_gib * 1024**3:
            break
        if j['state'] != DONE or not j.get('sha1') or not j.get('bundle_id') or any(
                r['state'] != DONE for r in rows if r.get('bundle_id') == j['bundle_id']):
            continue
        if any(r.get('replace_old') and r.get('planned') == j['dest'] and r.get('scope') == scope
               and r['url'] == url for r in rows):
            continue
        path = Path(j['path'])
        current = queue.jobs.get(j['id'])
        if not current or current.get('superseded') or current['dest'] != j['dest']:
            continue
        try:
            if client.scoped_root() != scope or client.verify(j)[0] != DONE:
                raise Problem('云端复核未通过')
            with locked(path, j['identity'], deleting=True) as src:
                if archive.digest_of(src, stop) != j['sha1']:
                    raise Problem('本地内容已变化')
                if not enabled() or root != settings.download_dir or total <= settings.cd2_limit_gib * 1024**3:
                    break
                if identity(path) != j['identity'] or current['state'] != DONE or current.get('superseded'):
                    continue
                if client.scoped_root() != scope or client.verify(j)[0] != DONE:
                    raise Problem('云端最终复核未通过')
                if not enabled() or root != settings.download_dir or total <= settings.cd2_limit_gib * 1024**3:
                    break
                if current['dest'] != j['dest'] or current.get('superseded') or current['state'] != DONE:
                    continue
                delete_verified(src)
            total -= j['identity'][2]
            queue.update(current, deleted=True, cleanup='已按容量上限永久删除本地原件')
        except (Problem, OSError, ValueError, RuntimeError) as exc:
            msg = str(exc) if isinstance(exc, Problem) else '本地文件不可用'
            if not stop.is_set() and current.get('cleanup') != msg:
                queue.update(current, cleanup=msg)
            break
        if total > settings.cd2_limit_gib * 1024**3:
            stop.wait(2)
