"""CD2 video layout. Cloud paths are token-relative and metadata never includes credentials."""
import hashlib
import re
import unicodedata
from pathlib import Path

from . import gdrive

BASE = '/' + gdrive.ROOT_NAME + '/' + gdrive.VIDEO_DIR
VIDEO = {'.mp4', '.mkv', '.mov', '.webm', '.flv', '.avi', '.m4v', '.ts'}
BV = re.compile(r'BV[0-9A-Za-z]{10}(?![0-9A-Za-z])')


def clean(text, limit=80):
    raw = unicodedata.normalize('NFC', str(text or ''))
    raw = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', '_', raw)
    raw = raw.strip(' .')[:limit].rstrip(' .')
    if re.match(r'(?i)^(?:CON|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³])(?:\.|$)', raw):
        raw = '_' + raw
    return raw or '未知'


def identifier(text):
    text = str(text or '')
    if not text:
        return ''
    if re.fullmatch(r'[a-zA-Z0-9_@-]{1,48}', text):
        return text
    return 'id-' + hashlib.sha256(text.encode()).hexdigest()[:16]


def metadata(platform, title, author, quality, meta, url='', vkey=''):
    site = clean(gdrive.platform_folder(platform), 36)
    uid = str(meta.get('uid') or '')
    raw = str(meta.get('id') or vkey.partition(':')[2])
    if raw.startswith(('http:', 'https:')):
        raw = ''
    part = ''
    if site.startswith('B站') or site.lower().startswith('bili'):
        if not re.fullmatch(r'[1-9]\d{0,19}', uid):
            match = re.match(r'https?://space\.bilibili\.com/([1-9]\d{0,19})(?:[/?#]|$)', meta.get('author_url', ''))
            uid = match[1] if match else ''
        bv = BV.search(raw) or BV.search(url or '')
        page = re.search(r'_p([1-9]\d{0,5})$', raw) or re.search(r'[?&]p=([1-9]\d{0,5})(?:&|$)', url or '')
        if bv:
            raw = bv[0]
            if page:
                part = f'P{int(page[1]):03d}'
    if not raw and url:
        raw = 'URL-' + hashlib.sha256(url.encode()).hexdigest()[:16]
    return dict(platform=site, uid=identifier(uid), author=clean(author or meta.get('author'), 32),
                title=clean(title), work=identifier(raw), part=part, quality=clean(quality, 32) if quality else '',
                burned=bool(meta.get('burned')), cid=identifier(meta.get('cid')),
                source={k: meta[k] for k in ('pub', 'date', 'dur', 'desc', 'tags', 'w', 'h', 'fps', 'vc', 'ac',
                                             'hdr', 'views', 'likes') if k in meta},
                original_title=str(title or ''), original_author=str(author or meta.get('author') or ''))


def record(h, history):
    meta = history.details([h['id']]).get(h['id'], {}) if history else {}
    result = metadata(h['platform'], h.get('title'), h.get('uploader'), h.get('quality'), meta,
                      h.get('url'), h.get('vkey') or '')
    if meta.get('archive_layout') and h.get('filepath'):
        from_layout(result, h['filepath'])
    result.update(download_identity=meta.get('download_identity'), download_time=meta.get('download_time'))
    return result


def folder(m, rows, url, scope):
    parts = [gdrive.ROOT_NAME, gdrive.VIDEO_DIR, m['platform']]
    author = '未识别作者'
    if m['uid']:
        suffix = ' [UID-' + m['uid'] + ']'
        author = m['author'] + suffix
        for row in rows:
            old = row.get('parts', [])
            if (row['url'] == url and row.get('scope') == scope and row.get('root') == '/'
                    and len(old) == 4 and old[:3] == parts and old[-1].endswith(suffix)
                    and (row.get('archive') or {}).get('uid') == m['uid']):
                author = old[-1]
                break
    return parts + [author]


def filename(m, media, digest, tail):
    tags = [m['work'] or 'SHA1-' + digest[:16]]
    if m['quality']:
        tags.append(m['quality'])
    suffix = ''.join(f' [{t}]' for t in tags) + tail
    prefix = m['part'] + ' - ' if m['part'] else ''
    title = m['title']
    while len((prefix + title + suffix).encode()) > 230 and title:
        title = title[:-1]
    return prefix + (title.rstrip(' .') or '视频') + suffix


def video_template(task, settings):
    """Reserve the same relative path before downloading, independent of container metadata."""
    from . import details
    v = task.video
    m = metadata(v.platform, v.title, v.uploader, task.tag, details.collect(v.info, task.option),
                 v.info.get('webpage_url') or v.url)
    parts = folder(m, (), '', '')
    root = Path(task.out_dir)
    if root.name == parts[0]:
        root = root.parent
    if m['uid']:
        cached = getattr(settings, '_cd2_authors', {}).get((m['platform'], m['uid']))
        if cached:
            parts[-1] = cached
        else:
            parent = root.joinpath(*parts[:3])
            if parent.is_dir():
                matches = [p.name for p in parent.iterdir() if p.name.endswith(' [UID-' + m['uid'] + ']')
                           and p.is_dir() and not p.is_symlink() and not p.is_junction()]
                if len(matches) == 1:
                    parts[-1] = matches[0]
    if not m['work']:
        m['work'] = 'ID-' + hashlib.sha256(repr((v.title, v.platform, v.uploader)).encode()).hexdigest()[:16]
    stem = Path(filename(m, {}, '', '.mp4')).stem
    parent = root.joinpath(*parts)
    # Reserve space for Windows, yt-dlp fragments and subtitle suffixes.
    while len(str(parent / stem).encode('utf-16-le')) > 436 and len(m['title']) > 1:
        m['title'] = m['title'][:-1].rstrip(' .') or '片'
        stem = Path(filename(m, {}, '', '.mp4')).stem
    task.archive_meta = dict(m, layout=parts, stem=stem)
    return str(parent / stem).replace('%', '%%') + '.%(ext)s'


def from_layout(m, path):
    """Only reuse the layout of a file actually downloaded under the archive tree."""
    path = Path(path)
    parents = list(path.parent.parts[-4:])
    if len(parents) != 4 or parents[:3] != [gdrive.ROOT_NAME, gdrive.VIDEO_DIR, m['platform']]:
        return
    if m['uid'] and not parents[-1].endswith(' [UID-' + m['uid'] + ']'):
        return
    if not m['uid'] and parents[-1] != '未识别作者':
        return
    if m['work'] and ('[' + m['work'] + ']') not in path.stem:
        return
    if inside('/' + '/'.join(parents + [path.name])):
        m.update(layout=parents, stem=path.stem)


def inside(path):
    return (path.startswith(BASE + '/') and '\\' not in path
            and all(p.strip() == p and p and not p.endswith('.') and ':' not in p
                    for p in path[1:].split('/')))


def matches(file, path, scope, size, digest):
    return (inside(path) and file.fullPathName in (path, scope + path)
            and file.isCloudFile and not file.isLocal and not file.isDirectory
            and file.size == size and file.fileHashes.get(2, '').strip().lower() == digest)


def digest_of(src, stop):
    sha = hashlib.sha1()
    while block := src.read(1024 * 1024):
        if stop.is_set():
            raise InterruptedError
        sha.update(block)
    src.seek(0)
    return sha.hexdigest()


def managed(rows, url, scope, directory):
    """Only opted-in application downloads whose local identity still matches."""
    from .cd2 import identity, Problem
    seen = set()
    for j in sorted(rows, key=lambda r: r.get('download_time') or r.get('created', 0)):
        if (not j.get('managed') or j['url'] != url or j.get('scope') != scope
                or not inside(j['dest']) or j.get('trashed') or j.get('deleted') or j.get('superseded')):
            continue
        path = Path(j['path'])
        if path in seen or path.suffix.lower() not in VIDEO or not path.is_relative_to(Path(directory).absolute()):
            continue
        try:
            if '..' not in path.parts and identity(path) == j['identity']:
                seen.add(path)
                yield j
        except (OSError, Problem):
            continue
