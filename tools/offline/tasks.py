"""下载任务、文件归属、谷歌云盘和打包。"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock
from testkit import PROGRAMS, needs_program, ROOT
from app import core, gdrive, task_store
from . import _TMP


@unittest.skipUnless(os.name == 'nt', 'Windows 文件权限')
class OutputPermissionsTest(unittest.TestCase):
    @staticmethod
    def permissions(path):
        import ctypes as c
        api = c.windll.advapi32
        data = c.create_string_buffer(65536)
        if not api.GetFileSecurityW(str(path), 4, data, len(data), c.byref(c.c_ulong())):
            raise c.WinError()
        control = c.c_ushort()
        if not api.GetSecurityDescriptorControl(data, c.byref(control), c.byref(c.c_ulong())):
            raise c.WinError()
        return control.value & 0x1000, data.raw   # SE_DACL_PROTECTED、完整的访问控制表

    @needs_program('ffmpeg')
    def test_rendered_files_inherit(self):
        from pathlib import Path
        from uuid import uuid4
        from app import danmaku, gif
        # 测试沙盒本身就是 mkdtemp，不能拿它当普通的下载目录。
        folder = Path(tempfile.gettempdir()) / uuid4().hex
        folder.mkdir()
        self.addCleanup(shutil.rmtree, folder)
        ff = PROGRAMS['ffmpeg']
        src, ass = folder / 'src.mp4', folder / 'test.ass'
        ass.write_text(danmaku.to_ass([], 160, 120), encoding='utf-8')
        subprocess.run([ff, '-v', 'error', '-f', 'lavfi', '-i', 'color=size=160x120:duration=0.3', src], check=True)
        original = src.read_bytes()
        protected, expected = self.permissions(ass)
        self.assertFalse(protected)
        mkdir = os.makedirs

        def deny(path, *args, **kwargs):
            if Path(path).parent == folder:
                raise PermissionError()
            return mkdir(path, *args, **kwargs)

        for fallback in (False, True):
            for ext in ('gif', 'mp4'):
                with self.subTest(ext=ext, fallback=fallback), mock.patch('os.makedirs', deny if fallback else mkdir):
                    dst = folder / f'成品{fallback}.{ext}'
                    if ext == 'gif':
                        gif.make(ff, src, dst)
                    else:
                        danmaku.burn(ff, src, ass, dst)
                    self.assertEqual(src.read_bytes(), original)
                    self.assertGreater(dst.stat().st_size, 0)
                    protected, acl = self.permissions(dst)
                    self.assertFalse(protected)
                    self.assertTrue(acl == expected, '成品的权限与旁边的新文件不同')


class SidecarTest(unittest.TestCase):
    def test_only_generated_attachments(self):
        d = tempfile.mkdtemp(dir=_TMP)
        names = ['Ep.1.mp4', 'Ep.1.jpg', 'Ep.1.zh-Hans.srt', 'Ep.1.danmaku.ass', 'Ep.1.danmaku.xml',
                 'Ep.1.5 特别篇.mp4', 'Ep.1.5 特别篇.jpg', 'Ep.1.笔记.txt', 'Ep.1.notes.txt', 'Ep.1.mp4.part']
        for n in names:
            open(os.path.join(d, n), 'wb').close()
        got = [os.path.basename(p) for p in gdrive.sidecars(os.path.join(d, 'Ep.1.mp4'))]
        self.assertEqual(got, ['Ep.1.danmaku.ass', 'Ep.1.danmaku.xml', 'Ep.1.jpg', 'Ep.1.zh-Hans.srt'])


class _FakeDrive:
    def __init__(self, remote):
        self.auth = types.SimpleNamespace(email="a@example.invalid", logged_in=True)
        self.remote = remote          # [{'id', 'size', 'md5Checksum'}]
        self.uploads = 0

    def ensure_folder(self, parts):
        return 'folder'

    def _list(self, name, parent, folder=False):
        return self.remote

    def find_same(self, *a, **k):
        return gdrive.Drive.find_same(self, *a, **k)

    def start_upload(self, path, parent, name):
        return 'session'

    def upload(self, path, session, progress, cancelled):
        self.uploads += 1
        return 'new-id'


class TaskEventsTest(unittest.TestCase):
    def test_once_and_only_for_the_selected_account(self):
        from app import task_events
        h = mock.Mock(history=None, _batch_done=0)
        h.settings.notify_done = False
        h.use_cd2 = False
        h.cloud_account.return_value = 'A'
        t = types.SimpleNamespace(id=1, status=core.RUNNING, cloud=True, cloud_account='A', filepath='x')
        previous = {}

        def changed(task, prev):
            task_events.on_status_changed(h, task, prev, None)

        def update(status):
            t.status = status
            task_events.advance(previous, t, changed)
        update(core.RUNNING)
        update(core.DONE)
        update(core.DONE)
        update(core.EXISTS)
        h.cloud_upload_task.assert_called_once_with(t)
        self.assertEqual(h._batch_done, 1)
        h.cloud_account.return_value = 'B'
        update(core.PAUSED)
        update(core.DONE)
        h.cloud_upload_task.assert_called_once_with(t)
        self.assertEqual(h._batch_done, 2)
        self.assertEqual(h._tasks_save_timer.start.call_count, 5)


class UploaderDedupTest(unittest.TestCase):
    def _run(self, remote_md5):
        d = tempfile.mkdtemp(dir=_TMP)
        path = os.path.join(d, 'v.mp4')
        with open(path, 'wb') as f:
            f.write(b'new!')
        drive = _FakeDrive([{'id': 'old-id', 'size': '4', 'md5Checksum': remote_md5}])
        up = gdrive.Uploader(drive, workers=0)
        up._persist = lambda: None
        recycled = []
        orig = gdrive.to_recycle_bin
        gdrive.to_recycle_bin = lambda p: recycled.append(p) or True
        try:
            j = {'path': path, 'account': gdrive.account_key(drive.auth), 'identity': gdrive._identity(path),
                 'folder': ['a'], 'size': 4, 'session': '', 'keep_local': False, 'state': 'running',
                 'done': 0}
            up._run(j)
        finally:
            gdrive.to_recycle_bin = orig
        return drive, j, recycled, up, path

    def test_same_name_size_but_different_content_is_uploaded(self):
        drive, j, recycled, _, _ = self._run(hashlib.md5(b'old!').hexdigest())
        self.assertEqual(drive.uploads, 1)
        self.assertEqual(j['file_id'], 'new-id')
        self.assertEqual(len(recycled), 1)          # 真传上去了，才按设置回收本地文件

    def test_identical_content_skips_upload(self):
        drive, j, recycled, _, _ = self._run(hashlib.md5(b'new!').hexdigest())
        self.assertEqual(drive.uploads, 0)
        self.assertEqual(j['file_id'], 'old-id')

    def test_replaced_file_is_not_considered_uploaded(self):
        _, _, _, up, path = self._run(hashlib.md5(b'new!').hexdigest())
        self.assertIsNotNone(up.uploaded_info(path))
        with open(path, 'wb') as f:
            f.write(b'a newer, longer version')
        self.assertIsNone(up.uploaded_info(path))


class TaskStoreTest(unittest.TestCase):
    def test_skipped_segments_survive_a_restart(self):
        """跳过了两片以后关掉软件，再打开接着下完：还是要告诉用户缺了多少。旧版本存的文件里没有这一项，也能读"""
        opt = core.QualityOption('1080p', '1080p', 'v', 'video', streams=[('v', 1)])
        info = {'id': 'v1', 'title': '测试', 'webpage_url': 'http://x/v', 'formats': [{'format_id': 'v', 'url': 'http://x/v'}]}
        t = core.DownloadTask(core.ParsedVideo(url='http://x/v', info=info, title='测试', platform='网页', duration=60, uploader='',
                                               options=[opt]), opt, _TMP)
        t.status = core.PAUSED
        t._frag.seen('v.mp4', 30)
        t._frag.missing.update({('v.mp4', 12): 'gone', ('v.mp4', 20): 'gone'})
        items = json.loads(json.dumps(task_store._snapshot([t])))
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'tasks.json')
        for old in (False, True):
            if old:
                items[0].pop('skipped')
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(items, f)
            with mock.patch.object(task_store, 'PATH', path):
                back, = task_store.load()
            self.assertEqual(back._frag.note(60), '' if old else '服务器上缺了 2 小段视频（约 4 秒），已跳过')

    def test_older_snapshot_cannot_overwrite_newer(self):
        old_path = task_store.PATH
        task_store.PATH = os.path.join(tempfile.mkdtemp(dir=_TMP), 'tasks.json')
        try:
            old_seq = task_store._next_seq()        # 后台线程先拿到旧快照……
            new_seq = task_store._next_seq()
            task_store._write([{'id': 'new'}], new_seq)     # ……退出时的同步保存先写完
            task_store._write([{'id': 'old'}], old_seq)     # 旧快照这时才拿到文件锁
            with open(task_store.PATH, encoding='utf-8') as f:
                self.assertEqual(json.load(f), [{'id': 'new'}])
        finally:
            task_store.PATH = old_path


class DriveTokenTest(unittest.TestCase):
    """谷歌云盘令牌：手机上以前是明文 JSON，现在和 B站登录一样加密；旧文件读出来就换成新格式"""

    def setUp(self):
        from app import secure_store
        self.ss = secure_store
        self.saved = (gdrive.TOKEN_PATH, gdrive.DIR, secure_store._backend)
        d = tempfile.mkdtemp(dir=_TMP)
        gdrive.DIR, gdrive.TOKEN_PATH = d, os.path.join(d, 'token.bin')
        # 假的 Keystore：按位取反，能看出来确实不是明文
        secure_store.set_backend(lambda b: bytes(x ^ 0xFF for x in b), lambda b: bytes(x ^ 0xFF for x in b))

    def tearDown(self):
        gdrive.TOKEN_PATH, gdrive.DIR, self.ss._backend = self.saved

    def _raw(self):
        with open(gdrive.TOKEN_PATH, 'rb') as f:
            return f.read()

    def test_old_plaintext_token_is_migrated(self):
        with open(gdrive.TOKEN_PATH, 'w', encoding='utf-8') as f:
            json.dump({'refresh_token': 'r-secret', 'email': 'a@b.c'}, f)
        self.assertEqual(gdrive.Auth._load_token(), ('r-secret', 'a@b.c'))
        raw = self._raw()
        self.assertTrue(raw.startswith(self.ss.MAGIC))
        self.assertNotIn(b'r-secret', raw)
        self.assertEqual(gdrive.Auth._load_token(), ('r-secret', 'a@b.c'))      # 新格式能读回来

    def test_new_token_is_encrypted_and_logout_removes_it(self):
        auth = gdrive.Auth.__new__(gdrive.Auth)
        auth._lock, auth._session = threading.Lock(), (lambda: None)
        auth.refresh_token, auth.email, auth._access, auth._expires = 'tok-2', 'x@y.z', None, 0
        auth._save_token()
        self.assertNotIn(b'tok-2', self._raw())
        self.assertEqual(gdrive.Auth._load_token(), ('tok-2', 'x@y.z'))
        auth.refresh_token = None                 # 不去谷歌那边撤销（离线）
        auth.logout()
        self.assertFalse(os.path.exists(gdrive.TOKEN_PATH))

    @unittest.skipUnless(os.name == 'nt', '旧的 Windows 令牌是 DPAPI 密文')
    def test_old_windows_dpapi_token_is_migrated(self):
        self.ss._backend = None
        with open(gdrive.TOKEN_PATH, 'wb') as f:
            f.write(self.ss.dpapi(json.dumps({'refresh_token': 'w-tok', 'email': ''}).encode(), True))
        self.assertEqual(gdrive.Auth._load_token(), ('w-tok', ''))
        self.assertTrue(self._raw().startswith(self.ss.MAGIC))
        self.assertEqual(gdrive.Auth._load_token(), ('w-tok', ''))


class PortableZipTest(unittest.TestCase):
    """免安装版 zip：程序文件夹里有个人数据（设置、登录、历史、日志……）就不生成"""

    def test_personal_files_are_found(self):
        sys.path.insert(0, os.path.join(ROOT, 'tools'))
        import make_portable_zip as mpz
        d = tempfile.mkdtemp(dir=_TMP)
        for rel in ('LinkDownloader.exe', '_internal/app/fonts/OFL.txt', '_internal/certifi/cacert.pem', 'ffmpeg/ffmpeg.exe'):
            os.makedirs(os.path.dirname(os.path.join(d, rel)) or d, exist_ok=True)
            open(os.path.join(d, rel), 'wb').close()
        self.assertEqual(mpz.find_personal(d), [])
        for rel in ('config.json', 'history.db', 'cookies/x.txt', 'logs/app.log'):
            os.makedirs(os.path.dirname(os.path.join(d, rel)) or d, exist_ok=True)
            open(os.path.join(d, rel), 'wb').close()
        found = {h.rstrip('\\/') for h in mpz.find_personal(d)}
        self.assertEqual(found, {'config.json', 'history.db', 'cookies', 'logs'})


@unittest.skipUnless(os.name == 'nt', '只有 Windows 电脑版用')
class BackgroundPriorityTest(unittest.TestCase):
    """干重活的子进程用「低于正常」优先级（1-11）"""

    def test_flags(self):
        from app import proc_job
        self.assertEqual(proc_job._program([r'C:\a b\FFmpeg.EXE', '-i', 'x']), 'ffmpeg')
        self.assertEqual(proc_job._program('"C:/a b/ffprobe.exe" -v error'), 'ffprobe')
        self.assertEqual(proc_job._program(['D:/x/pan-engine.exe', '-data']), 'pan-engine')
        self.assertEqual(proc_job._program(None), '')
        no_window = 0x08000000
        self.assertEqual(proc_job.background_flags(['ffmpeg', '-i'], no_window), no_window | 0x4000)
        self.assertEqual(proc_job.background_flags(['ffmpeg'], 0x20), 0x20)          # 调用方自己指定了优先级：不动
        self.assertEqual(proc_job.background_flags(['msedge.exe', '--x'], 0), 0)      # 内置浏览器、Deno 等不改
        self.assertEqual(proc_job.background_flags(['deno', 'run'], 0), 0)
