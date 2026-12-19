"""下载好的视频的详细信息（右键 / 长按 →「详细信息」）。电脑版和手机版共用。

两个来源：
- 下载时从解析结果里记下来的（collect，存进 history.db 的 meta 一列）：作者、发布时间、简介、标签、封面地址……
  这些以后再想看，视频可能已经删了。
- 文件本身的（media，由界面从文件里读：电脑版用 ffprobe，手机版用系统接口）：真正的分辨率、编码、码率、时长。
  弹幕版、片段、转过格式的文件和解析时说的不一样，以文件为准。
旧版本下载的记录没有第一种，有多少显示多少。
"""
import datetime
import json

MAX_DESC = 4000             # 简介最多记多少字（YouTube 的简介能有 5000 字）
MAX_TAGS = 20
_VC = (('avc', 'H.264'), ('h264', 'H.264'), ('hev', 'H.265'), ('hvc', 'H.265'), ('hevc', 'H.265'), ('h265', 'H.265'), ('dv', '杜比视界'),
       ('dolby', '杜比视界'), ('vp09', 'VP9'), ('vp9', 'VP9'), ('vp8', 'VP8'), ('av01', 'AV1'), ('av1', 'AV1'), ('gif', 'GIF'),
       ('mpeg4', 'MPEG-4'), ('mp4v', 'MPEG-4'))
_AC = (('mp4a', 'AAC'), ('aac', 'AAC'), ('opus', 'Opus'), ('flac', 'FLAC'), ('alac', 'ALAC'), ('mp3', 'MP3'), ('mpeg', 'MP3'),
       ('ec-3', '杜比数字+'), ('eac3', '杜比数字+'), ('ac-3', '杜比数字'), ('ac3', '杜比数字'), ('vorbis', 'Vorbis'))


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0


def codec_name(raw, audio=False):
    """avc1.640028 / h264 → H.264。认不出来的原样返回；没有（none）返回空的。"""
    v = (raw or '').lower()
    if v in ('', 'none', 'unknown'):
        return ''
    return next((name for head, name in (_AC if audio else _VC) if v.startswith(head)), raw)


def collect(info, option=None):
    """下载时从解析结果里记下来的：{author, pub, date, dur, views, likes, desc, tags, thumb, id, w, h, fps, vc, ac, hdr}，没有的就不写。"""
    out = {'author': info.get('uploader') or info.get('channel') or info.get('creator') or '',
           'uid': str(info.get('channel_id') or info.get('uploader_id') or ''),
           'cid': str(info.get('cid') or ''),
           'author_url': info.get('uploader_url') or info.get('channel_url') or '',
           'id': str(info.get('id') or ''), 'dur': round(_num(info.get('duration')), 1),
           'views': int(_num(info.get('view_count'))), 'likes': int(_num(info.get('like_count'))),
           'thumb': info.get('thumbnail') or '', 'desc': (info.get('description') or '').strip()[:MAX_DESC],
           'tags': [str(t) for t in info.get('tags') or [] if t][:MAX_TAGS]}
    ts = _num(info.get('release_timestamp')) or _num(info.get('timestamp'))
    if ts:
        out['pub'] = int(ts)
    elif len(str(info.get('upload_date') or '')) == 8:
        out['date'] = str(info['upload_date'])
    if out['desc'] in ((info.get('title') or '').strip(), '-', '—'):        # 抖音、快手的简介就是标题；B站 没写简介时是「-」
        out['desc'] = ''
    if out['thumb'].endswith('/transparent.png'):           # B站 很老的视频没有封面，给的是一张透明图
        out['thumb'] = ''
    by_id = {f.get('format_id'): f for f in info.get('formats') or []}
    for fid, _ in (option.streams if option else ()):
        f = by_id.get(fid) or {}
        if f.get('vcodec') not in (None, 'none'):
            out.update(w=int(_num(f.get('width'))), h=int(_num(f.get('height'))), fps=round(_num(f.get('fps')), 2), vc=f['vcodec'])
            if (f.get('dynamic_range') or 'SDR') != 'SDR':
                out['hdr'] = f['dynamic_range']
        if f.get('acodec') not in (None, 'none'):
            out['ac'] = f['acodec']
    return {k: v for k, v in out.items() if v}


def length(sec):
    sec = int(round(sec))
    return f'{sec // 3600}:{sec // 60 % 60:02d}:{sec % 60:02d}' if sec >= 3600 else f'{sec // 60}:{sec % 60:02d}'


def _fps(v):
    """29.97 → 30；片段的平均帧率会差一点点（60.1），也按整的显示"""
    return f'{round(v)} 帧' if abs(v - round(v)) < 0.15 and round(v) else f'{v:.1f} 帧'


def _size(n):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.0f} {unit}' if unit in ('B', 'KB') else f'{n:.1f} {unit}'
        n /= 1024


def _count(n):
    return f'{n / 1e8:.1f} 亿' if n >= 1e8 else f'{n / 1e4:.1f} 万' if n >= 1e4 else str(int(n))


def rows(rec, meta=None, media=None, where=''):
    """要显示的内容：[(名称, 内容, 种类)]。种类：'' 普通 / 'url' 链接 / 'path' 文件位置 / 'long' 长文字。
    rec：下载记录；meta：collect 记的；media：从文件里读的 {dur, w, h, fps, vc, ac, rate, hdr}；where：文件位置（手机版的不是路径）。"""
    meta, media = meta or {}, media or {}
    get = lambda k: media.get(k) or meta.get(k)                # noqa: E731 - 以文件为准
    out = []

    def add(name, value, kind=''):
        if value:
            out.append((name, str(value), kind))
    add('作者', meta.get('author') or rec.get('uploader'))
    add('平台', rec.get('platform'))
    if meta.get('pub'):
        add('发布时间', datetime.datetime.fromtimestamp(meta['pub']).strftime('%Y-%m-%d %H:%M'))
    elif meta.get('date'):
        d = meta['date']
        add('发布时间', f'{d[:4]}-{d[4:6]}-{d[6:]}')
    dur, full = _num(get('dur')), _num(meta.get('dur'))
    if dur:
        add('时长', length(dur) + (f'（完整视频 {length(full)}）' if full - dur > 3 else ''))      # 只下了一段
    if rec.get('count'):
        add('图片', f'{rec["count"]} 张')
    add('下载的是', (rec.get('quality') or '').replace('] [', ' · '))
    w, h, fps = get('w'), get('h'), _num(get('fps'))
    if w and h:
        add('分辨率', f'{int(w)}×{int(h)}' + (f' · {_fps(fps)}' if fps else ''))
    hdr = media.get('hdr') if media else meta.get('hdr')
    add('画面编码', ' · '.join(x for x in (codec_name(get('vc')), {'HDR10': 'HDR', 'DV': '杜比视界'}.get(hdr, hdr)) if x))
    add('声音编码', codec_name(media.get('ac') if media else meta.get('ac'), True) or ('没有声音' if media.get('vc') and 'ac' in media else ''))
    size = _num(rec.get('size'))
    rate = _num(media.get('rate')) or (size * 8 / media['dur'] if size and _num(media.get('dur')) else 0)
    if rate:
        add('总码率', f'{rate / 1e6:.1f} Mbps' if rate >= 1e6 else f'{rate / 1e3:.0f} kbps')
    add('大小', _size(size) if size else '')
    if rec.get('ts'):
        add('下载时间', datetime.datetime.fromtimestamp(rec['ts']).strftime('%Y-%m-%d %H:%M'))
    seen = [f'播放 {_count(meta["views"])}' if meta.get('views') else '', f'点赞 {_count(meta["likes"])}' if meta.get('likes') else '']
    add('下载时的数据', ' · '.join(x for x in seen if x))
    add('文件位置', where or rec.get('filepath'), 'path')
    add('原链接', rec.get('url'), 'url')
    add('标签', '、'.join(meta.get('tags') or []))
    add('简介', meta.get('desc'), 'long')
    return out


def as_text(title, items):
    """「复制全部」用的文字"""
    return '\n'.join([title, *(f'{name}：{value}' if kind != 'long' else f'{name}：\n{value}' for name, value, kind in items)])


def dumps(meta):
    return json.dumps(meta, ensure_ascii=False, separators=(',', ':')) if meta else ''


def loads(text):
    try:
        got = json.loads(text) if text else {}
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}
