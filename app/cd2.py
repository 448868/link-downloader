"""Windows CD2 upload queue. Verified video reuse and optional local recycling."""
import contextlib
import ctypes
import hashlib
import json
import msvcrt
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import grpc

from . import archive, archive_ops, archive_move, manifest, cd2_pb2 as pb, secure_store
from .config import DATA

HOME = Path(DATA, 'cd2')
SECRET = HOME / 'token.bin'
PREFIX = '/clouddrive.CloudDriveFileSrv/'
WAIT, SENDING, CHECK, DONE, FAIL = '等待', '上传中', '等待云端确认', '已验证', '失败'


LIVE_STAGES = ('云端传输中', '预处理', '云端排队', '等待预处理')
VISIBLE, CONFIRMED = '云端可见', '手动确认'


class Problem(Exception):
    pass


class DirectoryMissing(Problem):
    pass


class Temporary(Problem):
    pass


def endpoint(url):
    try:
        u = urlsplit(url)
        host = u.hostname
        port = u.port or (443 if u.scheme == 'https' else 80)
        if (not host or u.path not in ('', '/') or u.query or u.fragment or u.username is not None
                or not re.fullmatch(r'[a-z0-9.:-]+', host)
                or u.scheme not in ('https', 'http')
                or u.scheme == 'http' and host not in ('127.0.0.1', '::1')):
            raise ValueError
        return u.scheme, f'[{host}]:{port}' if ':' in host else f'{host}:{port}'
    except ValueError:
        raise Problem('地址须为回环 IP 或受信任的 HTTPS 服务，不含路径和账号') from None


def join(root, *parts):
    if not root.startswith('/'):
        raise Problem('请选择 CD2 绝对目录')
    names = ([] if root == '/' else root[1:].split('/')) + list(parts)
    for name in names:
        if (not name or name != name.strip() or name.endswith('.') or
                re.search(r'[/\\:\x00-\x1f]', name)):
            raise Problem('路径包含无效目录或文件名')
    return '/' + '/'.join(names)


def token_for(url, entered=''):
    endpoint(url)
    if not entered:
        obj = secure_store.read_json(str(SECRET)) or {}
        if obj.get('url') == url:
            entered = obj.get('token', '')
    if not re.fullmatch('[!-~]+', entered):
        raise Problem('请在本机输入此地址的令牌')
    return entered


def save_token(url, entered):
    if os.name != 'nt':
        raise Problem('需要 Windows DPAPI')
    secure_store.write_json(str(SECRET), dict(url=url, token=token_for(url, entered)))


class Client:
    def __init__(self, url, entered=''):
        scheme, target = endpoint(url)
        self.permissions = None
        self.headers = (('authorization', 'Bearer ' + token_for(url, entered)),)
        options = [('grpc.enable_http_proxy', 0), ('grpc.enable_retries', 0)]
        self.channel = (grpc.secure_channel(target, grpc.ssl_channel_credentials(), options)
                        if scheme == 'https' else grpc.insecure_channel(target, options))

    def call(self, method, request, reply):
        stream = method == 'GetSubFiles'
        factory = self.channel.unary_stream if stream else self.channel.unary_unary
        rpc = factory(PREFIX + method, response_deserializer=reply.FromString)
        try:
            metadata = () if method == 'GetApiTokenInfo' else self.headers
            result = rpc(request.SerializeToString(), metadata=metadata, timeout=25)
            return [f for page in result for f in page.subFiles] if stream else result
        except grpc.RpcError as exc:
            code = exc.code()
            if code in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED):
                raise Temporary('连接中断或超时') from None
            if method == 'GetSubFiles' and code == grpc.StatusCode.NOT_FOUND:
                raise DirectoryMissing(f'目录不可用（{request.path}），请检查该层目录') from None
            reason = {grpc.StatusCode.UNAUTHENTICATED: '令牌失效，请重新配置',
                      grpc.StatusCode.PERMISSION_DENIED: '缺少权限或超出授权目录',
                      grpc.StatusCode.RESOURCE_EXHAUSTED: '请检查配额与空间'}.get(code, code.name)
            raise Problem(f'{method} · {reason}') from None

    def token_root(self):
        token = self.headers[0][1].removeprefix('Bearer ')
        info = self.call('GetApiTokenInfo', pb.StringValue(value=token), pb.TokenInfo)
        if info.HasField('permissions'):
            self.permissions = info.permissions
        return join(info.rootDir.rstrip('/') or '/')

    def permission_note(self):
        p = self.permissions
        if p is None:
            return '服务未返回权限清单'
        missing = [name for name, allowed in [('列出文件', p.allow_list), ('创建文件夹', p.allow_create_folder),
                                              ('创建文件', p.allow_create_file), ('写入', p.allow_write)] if not allowed]
        note = '缺少权限：' + '、'.join(missing) if missing else '已授权建目录和写入'
        if not p.allow_rename or not p.allow_move:
            note += ' · 自动归档需要重命名和移动权限'
        if not p.allow_get_transfer_tasks:
            note += ' · 未授权获取传输任务，仍可核对云端文件'
        return note

    def scoped_root(self):
        scope = self.token_root()
        if scope == '/':
            raise Problem('根目录上传需要限定到专用子目录的令牌')
        return scope

    def files(self, path):
        return self.call('GetSubFiles', pb.ListSubFileRequest(path=join(path), forceRefresh=True),
                         pb.SubFilesReply)

    def prepare(self, root, parts, name, expected_scope=''):
        if expected_scope or root == '/':
            actual = self.scoped_root() if root == '/' else self.token_root()
            if expected_scope and actual != expected_scope:
                raise Problem('令牌根目录已变化，请重新保存连接并确认目标后重试')
        parent = root
        for part in parts:
            child = join(parent, part)
            match = next((f for f in self.files(parent) if f.name.casefold() == part.casefold()), None)
            if match is None:
                r = self.call('CreateFolder', pb.CreateFolderRequest(parentPath=parent, folderName=part),
                              pb.CreateFolderResult)
                if not r.result.success:
                    raise Problem('创建分类目录失败，请检查权限')
            elif not match.isDirectory or match.name != part:
                raise Problem('分类目录重名')
            parent = child
        if any(f.name.casefold() == name.casefold() for f in self.files(parent)):
            raise Problem('目标重名，已保留双方，请更换目录')
        return parent

    def send(self, parent, name, src, size, closing, progress=None):
        handle = self.call('CreateFile', pb.CreateFileRequest(parentPath=parent, fileName=name),
                           pb.CreateFileResult).fileHandle
        digest = hashlib.sha1()
        offset = 0
        while chunk := src.read(1024 * 1024):
            req = pb.WriteFileRequest(fileHandle=handle, startPos=offset, length=len(chunk), buffer=chunk)
            result = self.call('WriteToFile', req, pb.WriteFileResult)
            if result.bytesWritten != len(chunk):
                raise Problem('CD2 写入不完整')
            offset += len(chunk)
            digest.update(chunk)
            if progress:
                progress(offset)
        if offset != size:
            raise Problem('源文件大小改变')
        closing(digest.hexdigest())
        result = self.call('CloseFile', pb.CloseFileRequest(fileHandle=handle), pb.FileOperationResult)
        if not result.success:
            raise Problem('CD2 关闭文件失败，请检查上传队列')

    def verify(self, job):
        job.pop('remote_status', None)
        path = job['dest']
        parent, name = path.rsplit('/', 1)
        req = pb.GetUploadFileListRequest(getAll=True, filter=name)
        try:
            items = self.call('GetUploadFileList', req, pb.GetUploadFileListResult).uploadFiles
        except Problem as exc:
            if not any(reason in str(exc) for reason in ('缺少权限', 'UNIMPLEMENTED', '令牌失效')):
                raise
            items = []
        paths = {path}
        if job.get('scope'):
            paths.add(job['scope'].rstrip('/') + path)
        matches = [i for i in items if i.destPath in paths]
        size = job['identity'][2]
        if len(matches) > 1:
            return CHECK, '匹配到多个同路径的传输任务，暂无法区分'
        if matches:
            item = matches[0]
            status = pb.UploadFileInfo
            if item.statusEnum in (status.Cancelled, status.Error, status.FatalError, status.Ignored, status.Skipped):
                raise Problem('CD2 上传异常，请在 CD2 核对任务')
            if item.size != size:
                return CHECK, 'CD2 任务大小与本次发送的大小不一致'
            if item.statusEnum != status.Finish:
                job['remote_bytes'] = min(item.transferedBytes, size)
                job['remote_status'] = {0: '等待预处理', 1: '预处理', 3: '云端传输中',
                                        4: '云端暂停', 7: '云端排队'}.get(item.statusEnum, '核对中')
                return CHECK, job['remote_status']
            if item.status.strip().casefold() in {
                    '秒传', '秒传成功', 'rapid upload completed', 'instant upload completed'}:
                job['instant'] = True

        # Finished tasks may disappear. Always refresh the exact parent under this token.
        files = [f for f in self.files(parent or '/') if f.fullPathName in paths and not f.isDirectory]
        if len(files) != 1:
            return CHECK, '云端目录尚未返回唯一匹配的文件，将自动核对'
        remote = files[0]
        if remote.isLocal or not remote.isCloudFile:
            return CHECK, '目前仅看到本地缓存，等待云端文件'
        if remote.size != size:
            return CHECK, '云端文件大小仍不一致，将自动核对'
        digest = remote.fileHashes.get(2, '').strip().lower()
        if not job.get('sha1'):
            return CHECK, '缺少本次完整写入的校验值，无法自动确认'
        if not digest:
            return VISIBLE, '云端路径和大小一致，CD2 未提供 SHA-1，未校验内容'
        if digest != job['sha1']:
            raise Problem('云端 SHA-1 与本次发送内容不一致，已保留本地原件')
        return DONE, '云端文件路径、大小和 SHA-1 均一致'


def identity(path):
    if any(p.is_symlink() or os.path.isjunction(p) for p in (path, *path.parents)):
        raise Problem('跳过链接文件')
    st = path.stat()
    if not path.is_file() or not st.st_size or re.search(
            r'(?i)\.(part(?:-frag\d+)?|tmp|temp|ytdl|crdownload|aria2|download)(\.|$)', path.name):
        raise Problem('不是已完成文件')
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


@contextlib.contextmanager
def locked(path, expected, *, deleting=False):
    # Share reads only. Reject active writers and prevent replacement during upload.
    create = ctypes.WinDLL('kernel32', use_last_error=True).CreateFileW
    create.restype = ctypes.c_void_p
    access = 0x80000000 | (0x10000 if deleting else 0)  # GENERIC_READ, DELETE
    handle = create(str(path), access, 1, None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise Temporary('文件仍在写入或无法读取')
    with os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY), 'rb') as src:
        st = os.fstat(src.fileno())
        if identity(path) != expected or [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns] != expected:
            raise Problem('源文件已改变，请重新选择')
        yield src


def target_root(root, scope=''):
    return (scope.rstrip('/') + root).rstrip('/') or '/'


def job_key(url, root, path, ident):
    return hashlib.sha256(json.dumps([url, root, str(path).casefold(), ident]).encode()).hexdigest()


HISTORY_STATES = {DONE, VISIBLE, CONFIRMED, FAIL, '已替换'}


class Queue:
    def __init__(self, home=HOME, on_change=None):
        self.on_change = on_change
        self.monitor_wake = threading.Event()
        self.force_check = threading.Event()
        self.reader = None
        self.settings = None
        self.next_manifest = self.next_pull = 0
        self.manifest_status = '等待连接'
        self.pull_requested = False
        self.force_manifest = threading.Event()
        self.manifest_busy = False
        self.index_path = home / 'video-index.json'
        self.index_lock = threading.Lock()
        try:
            self.index = json.loads(self.index_path.read_text('utf8'))
            if not isinstance(self.index, dict) or not isinstance(self.index.get('files'), list) or any(
                    not isinstance(r, list) or len(r) != 3 or not isinstance(r[2], str)
                    for r in self.index.get('files', [])):
                self.index = {}
        except (ValueError, OSError):
            self.index = {}
        self.path = home / 'jobs.json'
        self.lock = threading.RLock()
        self._serial = threading.Lock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = self.client = None
        self.jobs = {}
        if self.path.exists():
            self.jobs = json.loads(self.path.read_text('utf8'))
        for j in self.jobs.values():
            j.pop('manual_check', None)
            if j['state'] == SENDING:
                j.update(state=CHECK if j['started'] else WAIT, note='上次传输中断，核对目标')

    def rebuild_index(self, url, scope):
        if not self.index_lock.acquire(False):
            return '已有索引任务正在运行'
        try:
            stop = self.stop
            client = Client(url)
            try:
                files = archive_ops.scan(self, client, scope, stop)
            finally:
                client.channel.close()
            index = dict(url=url, scope=scope, files=files)
            self.index_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.index_path.with_suffix('.tmp')
            tmp.write_text(json.dumps(index, ensure_ascii=False), encoding='utf8')
            tmp.replace(self.index_path)
            self.index = index
            return f'视频分区索引已更新 · {len(files)} 个有 SHA-1 的文件'
        except (Problem, OSError, ValueError) as exc:
            return str(exc) if isinstance(exc, Problem) else '索引未完成，请检查服务和本地空间'
        finally:
            self.index_lock.release()

    def update(self, j, **changes):
        with self.lock:
            if changes.get('state') in (WAIT, SENDING, CHECK):
                j.pop('history_hidden', None)
            j.update(changes, updated=time.time())
            if changes.get('state') == DONE and (j.get('original') or j.get('replaced')):
                for old in self.jobs.values():
                    if (old is j or old['url'] != j['url'] or old.get('scope') != j.get('scope')
                            or old['state'] != DONE or old.get('superseded')):
                        continue
                    if old['dest'] == j.get('original') and old.get('sha1') == j['sha1']:
                        old.update(dest=j['dest'], parts=j['parts'], note='已迁移至规范目录')
                    elif old['dest'] == j['dest'] and old.get('sha1') != j['sha1']:
                        old.update(superseded=True, state='已替换', note='该版本已被较新的同名文件替换')
            self._save_jobs()
        if self.on_change:
            self.on_change()

    def _save_jobs(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.jobs, ensure_ascii=False), encoding='utf8')
        tmp.replace(self.path)

    def set_history_hidden(self, rows, hidden):
        # Keep job identities for inventory, remote verification, manifest and quota.
        with self.lock:
            changed = []
            for row in rows:
                job = self.jobs.get(row['id'])
                if (job and job['state'] in HISTORY_STATES and job['state'] == row['state']
                        and job.get('updated') == row.get('updated')
                        and job.get('history_hidden', False) != hidden):
                    changed.append((job, job.get('history_hidden')))
                    job['history_hidden'] = hidden
            if not changed:
                return 0
            try:
                self._save_jobs()
            except OSError:
                for job, old in changed:
                    if old is None:
                        job.pop('history_hidden')
                    else:
                        job['history_hidden'] = old
                raise
        if self.on_change:
            self.on_change()
        return len(changed)

    def rows(self):
        with self.lock:
            return [j.copy() for j in self.jobs.values()]

    def add(self, path, parts, task, url, root, bundle=None, scope='', archive_meta=None):
        path = Path(path).absolute()
        ident = identity(path)
        join(root, *parts, path.name)
        key = job_key(url, target_root(root, scope), path, ident)
        with self.lock:
            if key in self.jobs or job_key(url, root, path, ident) in self.jobs:
                return False
            # CreateFile has no exclusive-create flag. Give each new transfer a unique name.
            stem, suffix = bundle or (path.stem, os.urandom(8).hex())
            if not path.name.startswith(stem + '.'):
                stem = path.stem
            name = f'{stem} [{suffix}]{path.name[len(stem):]}'
            j = dict(id=key, task=task, path=str(path), identity=ident, url=url, root=root,
                     parts=parts, dest=join(root, *parts, name), state=WAIT, note='', started=False,
                     scope=scope, created=time.time(), sent=0)
            if archive_meta and bundle and (path.suffix.lower() in archive.VIDEO or archive.gdrive.is_sidecar(stem, path.name)):
                primary = path.suffix.lower() in archive.VIDEO
                parts = archive.folder(archive_meta, self.rows(), url, scope)
                j.update(archive=archive_meta, bundle_id=suffix, primary=primary, tail=path.name[len(stem):],
                         parts=parts, dest=join(root, *parts, path.name),
                         download_time=archive_meta.get('download_time'),
                         managed=bool(primary and (
                             (archive_meta.get('managed') and task.startswith('task:')) or
                             (task.startswith('rec:') and archive_meta.get('download_identity') == ident))))
            self.jobs[key] = j
            try:
                self.update(j)
            except OSError:
                del self.jobs[key]
                raise
        self.wake.set()
        return True

    def retarget(self, key, url, root, scope='', *, waiting=False):
        # Never replay a create/write with unknown outcome.
        with self.lock:
            old = self.jobs.get(key)
            if not old or old['started'] or old['state'] != (WAIT if waiting else FAIL) or old['url'] != url or not root:
                raise Problem('只能调整同一服务上尚未写入的失败任务')
            if old.get('relocating') and old.get('scope') != scope:
                raise Problem('整理期间令牌范围已变化，请恢复原连接')
            new_key = job_key(url, target_root(root, scope), old['path'], old['identity'])
            if key != new_key and new_key in self.jobs:
                raise Problem('当前目录已有相同任务，请查看已有记录')
            dest = join(root, *old['parts'], old['dest'].rsplit('/', 1)[1])
            new = dict(old, id=new_key, root=root, scope=scope, dest=dest, state=WAIT, note='')
            del self.jobs[key]
            self.jobs[new_key] = new
            try:
                self.update(new)
            except OSError:
                del self.jobs[new_key]
                self.jobs[key] = old
                raise
        if not waiting:
            self.wake.set()
        return new

    def confirm(self, key):
        with self.lock:
            j = self.jobs[key]
            if j.get('replace_old') or j['state'] not in (CHECK, VISIBLE) or j.get('remote_status') or not j.get('sha1'):
                raise Problem('任务状态已变化，请刷新后重试')
            self.update(j, state=CONFIRMED, note='已由用户在网盘确认，保留本地原件')

    def arrange(self, key):
        with self.lock:
            j = self.jobs[key]
            if (j['state'] != DONE or not j.get('reused') or j.get('superseded')
                    or not archive.inside(j['dest']) or not archive.inside(j.get('planned', ''))
                    or j['dest'] == j['planned']):
                raise Problem('无法整理该记录')
            self.update(j, relocating=j['dest'], original=j['dest'], state=WAIT, started=False, note='等待归档')
        self.wake.set()

    def retry(self, key):
        j = self.jobs[key]
        if j['state'] in (FAIL, CHECK, VISIBLE):
            self.update(j, state=CHECK if j['started'] else WAIT, manual_check=False, note='正在重新核对' if j['started'] else '')
            self.wake.set()
            self.monitor_wake.set()

    def start(self, url, changed):
        self.close()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, args=(url, changed, self.stop), daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        self.monitor_wake.set()
        reader = self.reader
        if reader:
            reader.channel.close()
        client = self.client
        if client:
            client.channel.close()

    def run(self, url, changed, stop):
        with self._serial:
            if stop.is_set():
                return
            watcher = threading.Thread(target=self.monitor, args=(url, stop), daemon=True)
            watcher.start()
            try:
                self.send_waiting(url, changed, stop)
            finally:
                stop.set()
                self.monitor_wake.set()
                watcher.join()

    def send_waiting(self, url, changed, stop):
        previous = None
        while not stop.is_set():
            self.wake.clear()
            if stop.is_set():
                return
            try:
                self.client = Client(url)
                scope = self.client.scoped_root()
            except (OSError, Problem, grpc.RpcError, ValueError):
                scope = ''
            finally:
                if self.client:
                    self.client.channel.close()
                    self.client = None
            if stop.is_set():
                return
            if scope != previous:
                changed(scope, stop)
                previous = scope
            if not scope:
                self.wake.wait(30)
                continue
            for row in self.rows():
                if stop.is_set() or self.wake.is_set():
                    break
                if row['url'] != url or row['state'] != WAIT or row['started']:
                    continue
                try:
                    job = self.jobs.get(row['id'])
                    if not job or job['started'] or job['state'] != WAIT:
                        continue
                    if job['root'] != '/' or job.get('scope') != scope:
                        job = self.retarget(row['id'], url, '/', scope, waiting=True)
                    self.process(job, stop, defer=True)
                    if job['state'] == CHECK:
                        self.monitor_wake.set()
                except Problem as exc:
                    self.update(job, state=FAIL, note=str(exc))
                except OSError:
                    return
            if not stop.is_set() and not self.wake.is_set():
                if self.settings:
                    self.sync_manifest(url, scope, stop)
                if self.settings and self.settings.cd2_delete_over_limit:
                    try:
                        self.client = Client(url)
                        archive_ops.trim(self, self.client, url, scope, stop)
                    except (OSError, Problem, ValueError, grpc.RpcError):
                        pass
                    finally:
                        if self.client:
                            self.client.channel.close()
                            self.client = None
                self.wake.wait(60)

    def sync_manifest(self, url, scope, stop):
        try:
            self.manifest_busy = True
            force = self.force_manifest.is_set()
            self.force_manifest.clear()
            status = manifest.sync(self, url, scope, stop, force=force)
            if (not stop.is_set() and self.settings.cd2_sync_metadata and
                    (self.pull_requested or time.monotonic() >= self.next_pull)):
                self.pull_requested = False
                self.next_pull = time.monotonic() + 3600
                try:
                    status += ' · ' + manifest.pull(self, url, scope, stop)
                except DirectoryMissing:
                    status += ' · 暂无云端清单'
                except Exception:
                    status += ' · 读取失败，请检查 CD2 读取权限'
        except Problem as exc:
            status = '清单同步未完成 · ' + str(exc)
        except Exception:
            status = '清单同步未完成，请检查服务与本地空间'
        finally:
            self.manifest_busy = False
        if status != self.manifest_status:
            self.manifest_status = status
            if self.on_change:
                self.on_change()

    def refresh_checks(self):
        self.force_check.set()
        self.monitor_wake.set()

    def monitor(self, url, stop):
        # Separate channel so sending the next video cannot stall an earlier cloud transfer.
        due = {}
        while not stop.is_set():
            self.monitor_wake.clear()
            if stop.is_set():
                return
            if self.force_check.is_set():
                self.force_check.clear()
                due.clear()
            pending = [r for r in self.rows() if r['state'] == CHECK and r['url'] == url and r['started']]
            jobs = [r for r in pending if due.get(r['id'], 0) <= time.monotonic()
                    or r.get('note') == '正在重新核对']
            if jobs:
                try:
                    self.reader = Client(url)
                    scope = self.reader.scoped_root()
                    for row in jobs:
                        if stop.is_set():
                            return
                        key = row['id']
                        due[key] = time.monotonic() + 60
                        if row.get('scope') and row['scope'] != scope:
                            continue
                        before = row.copy()
                        try:
                            if row.get('replace_old'):
                                state, note = archive_move.publish(self.reader, row, stop)
                            else:
                                state, note = self.reader.verify(row)
                        except Temporary as exc:
                            state, note = CHECK, str(exc)
                        except Problem as exc:
                            note = str(exc)
                            state = CHECK if isinstance(exc, DirectoryMissing) or note.startswith(
                                ('GetUploadFileList', 'GetSubFiles')) else FAIL
                        row.update(state=state, note=note)
                        if state == CHECK and (row.get('remote_status') in LIVE_STAGES or
                                               time.time() - row.get('accepted', 0) < 15):
                            due[key] = time.monotonic() + 1
                        if not row.get('remote_status'):
                            row['remote_status'] = None
                        if row != before and not stop.is_set():
                            with self.lock:
                                job = self.jobs.get(key)
                                if job == before:
                                    self.update(job, state=state, note=note, remote_status=row.get('remote_status'),
                                                dest=row['dest'], parts=row['parts'], replaced=row.get('replaced', False),
                                                replace_old=row.get('replace_old'),
                                                remote_bytes=row.get('remote_bytes', 0), instant=row.get('instant', False))
                                    if state == DONE and self.settings:
                                        self.wake.set()
                except (OSError, Problem, ValueError, grpc.RpcError):
                    for row in jobs:
                        due[row['id']] = time.monotonic() + 30
                finally:
                    if self.reader:
                        self.reader.channel.close()
                        self.reader = None
            ids = {j['id'] for j in self.rows() if j['state'] == CHECK and j['url'] == url}
            due = {k: v for k, v in due.items() if k in ids}
            delay = max(0, min(due.values()) - time.monotonic()) if due else None
            self.monitor_wake.wait(delay)

    def process(self, j, stop, defer=False):
        for attempt in range(3):
            if stop.is_set():
                return
            try:
                self.client = Client(j['url'])
                if stop.is_set():
                    return
                verifying = j['started']
                if not verifying:
                    self.update(j, state=SENDING, note='正在检查目标目录', sent=0)
                    if j.get('relocating') and j.get('original') and j['scope'] == self.client.scoped_root():
                        target = j['planned']
                        if (not archive_move.lookup(self.client, j['scope'], target)
                                or self.client.verify(dict(j, dest=target))[0] != DONE):
                            source = j['relocating']
                            mid = join(source.rsplit('/', 1)[0], target.rsplit('/', 1)[1])
                            if not archive_move.lookup(self.client, j['scope'], source):
                                source = mid
                            archive_move.normalize(self, j, source, target, stop)
                        self.update(j, dest=target, parts=target.split('/')[1:-1], state=DONE, started=True,
                                    reused=True, relocating=None, note='已在云端归档 · 未重复上传')
                        return
                    path = Path(j['path'])
                    name = j['dest'].rsplit('/', 1)[1]
                    if join(j['root'], *j['parts'], name) != j['dest']:
                        raise Problem('目标路径异常')
                    with locked(path, j['identity']) as src:
                        if j.get('archive'):
                            if archive_ops.plan(self, j, src, stop):
                                return
                            name = j['dest'].rsplit('/', 1)[1]
                        if stop.is_set():
                            raise InterruptedError
                        parent = self.client.prepare(j['root'], j['parts'], name, j.get('scope'))
                        self.update(j, started=True, note='正在写入 CD2')
                        self.client.send(parent, name, src, j['identity'][2],
                                         lambda sha: self.update(j, sha1=sha),
                                         lambda offset: j.update(sent=offset))
                    self.update(j, state=CHECK, note='CD2 已接收，正在核对云端', accepted=time.time())
                    if defer:
                        return
                if verifying and j.get('scope') and self.client.token_root() != j['scope']:
                    raise Problem('令牌根目录已变化，请恢复原连接核对')
                if j.get('replace_old'):
                    state, note = archive_move.publish(self.client, j, stop)
                else:
                    state, note = self.client.verify(j)
                with self.lock:
                    if j['state'] != CONFIRMED:
                        self.update(j, state=state, note=note, manual_check=False)
                return
            except Exception as exc:
                note = str(exc) if isinstance(exc, Problem) else '文件或服务不可用'
                if isinstance(exc, Temporary) and attempt < 2 and not j['started']:
                    self.update(j, state=WAIT, note=f'{note}，重试 {attempt + 1}/2')
                    stop.wait(2 ** attempt)
                    continue
                if stop.is_set() and not j['started']:
                    self.update(j, state=WAIT, note='已暂停')
                    return
                checking = j['started'] and (isinstance(exc, Temporary) or stop.is_set()
                                              or note.startswith(('GetUploadFileList', 'GetSubFiles')))
                if isinstance(exc, DirectoryMissing):
                    checking = j['started']
                    note = str(exc) + '。请检查 CD2 令牌根目录和分类目录'
                with self.lock:
                    if j['state'] != CONFIRMED:
                        self.update(j, state=CHECK if checking else FAIL, note=note)
                return
            finally:
                if self.client:
                    self.client.channel.close()
                    self.client = None
