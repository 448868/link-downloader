"""Offline Windows integration tests. Never reads the user's settings or credentials."""
import hashlib
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import grpc

profile = tempfile.TemporaryDirectory()
os.environ['APPDATA'] = profile.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import cd2 as c, config, core, gui, update_ui
from app.cd2 import pb


class TestCD2(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.path = self.base / '演示.mp4'
        self.path.write_bytes(b'a' * (1024 * 1024 + 5))
        self.q = c.Queue(self.base)
        self.calls = []
        self.scope = '/115/临时'
        self.directories = None
        self.listed = []
        self.data = bytearray()
        self.rpc_errors = {}
        self.files = []
        self.tasks = []
        server = grpc.server(ThreadPoolExecutor(2))
        services = {}
        for method, request in [('GetApiTokenInfo', pb.StringValue), ('GetSubFiles', pb.ListSubFileRequest),
                                ('GetUploadFileList', pb.GetUploadFileListRequest),
                                ('RenameFile', pb.RenameFileRequest), ('MoveFile', pb.MoveFileRequest),
                                ('CreateFolder', pb.CreateFolderRequest),
                                ('CreateFile', pb.CreateFileRequest),
                                ('WriteToFile', pb.WriteFileRequest),
                                ('CloseFile', pb.CloseFileRequest)]:
            factory = (grpc.unary_stream_rpc_method_handler if method == 'GetSubFiles'
                       else grpc.unary_unary_rpc_method_handler)
            services[method] = factory(lambda r, ctx, m=method: self.respond(m, r, ctx),
                                       request_deserializer=request.FromString,
                                       response_serializer=lambda r: r.SerializeToString())
        server.add_generic_rpc_handlers([grpc.method_handlers_generic_handler(
            'clouddrive.CloudDriveFileSrv', services)])
        self.url = 'http://127.0.0.1:' + str(server.add_insecure_port('127.0.0.1:0'))
        server.start()
        self.addCleanup(lambda: server.stop(0).wait())
        auth = patch.object(c.secure_store, 'read_json', return_value={'url': self.url, 'token': 'fake-only'})
        auth.start()
        self.addCleanup(auth.stop)
        self.args = self.path, ['视频'], 'task:1', self.url, '/测试'
        self.q.add(*self.args)
        self.job = next(iter(self.q.jobs.values()))

    def respond(self, method, r, ctx):
        if method == 'GetApiTokenInfo':
            self.assertNotIn('authorization', dict(ctx.invocation_metadata()))
            self.assertEqual(r.value, 'fake-only')
            return pb.TokenInfo(rootDir=self.scope)
        self.assertEqual(dict(ctx.invocation_metadata())['authorization'], 'Bearer fake-only')
        self.calls.append(method)
        if method in self.rpc_errors:
            ctx.abort(self.rpc_errors[method], 'fake-only')
        if method == 'GetSubFiles':
            self.assertTrue(r.forceRefresh)
            self.listed.append(r.path)
            if self.directories is not None and r.path not in self.directories:
                ctx.abort(grpc.StatusCode.NOT_FOUND, 'unknown')
            return iter([pb.SubFilesReply(subFiles=self.files)])
        if method in ('RenameFile', 'MoveFile'):
            old = r.theFilePath if method == 'RenameFile' else r.theFilePaths[0]
            src = next(f for f in self.files if f.fullPathName == self.scope + old)
            if method == 'RenameFile':
                dest = old.rsplit('/', 1)[0] + '/' + r.newName
            else:
                self.assertFalse(r.moveAcrossClouds)
                self.assertTrue(r.HasField('conflictPolicy'))
                dest = r.destPath + '/' + old.rsplit('/', 1)[1]
                if r.conflictPolicy == pb.MoveFileRequest.Overwrite:
                    self.files = [f for f in self.files if f.fullPathName != self.scope + dest]
                else:
                    self.assertFalse(any(f.fullPathName == self.scope + dest for f in self.files))
            src.fullPathName = self.scope + dest
            return pb.FileOperationResult(success=True)
        if method == 'CreateFolder':
            return pb.CreateFolderResult(result=pb.FileOperationResult(success=True))
        if method == 'CreateFile':
            self.assertEqual(c.join(r.parentPath, r.fileName), self.job['dest'])
            return pb.CreateFileResult(fileHandle=7)
        if method == 'WriteToFile':
            self.assertEqual((r.fileHandle, r.startPos, r.length), (7, len(self.data), len(r.buffer)))
            self.data.extend(r.buffer)
            return pb.WriteFileResult(bytesWritten=len(r.buffer))
        if method == 'CloseFile':
            self.assertEqual(r.fileHandle, 7)
            return pb.FileOperationResult(success=True)
        return pb.GetUploadFileListResult(uploadFiles=self.tasks)

    def process(self):
        self.q.process(self.job, threading.Event())
        self.assertTrue(self.path.exists())
        self.assertNotIn('fake-only', self.q.path.read_text('utf8'))
        return self.job['state']

    def test_transfer_confirmation(self):
        self.assertEqual(self.process(), c.CHECK)
        self.assertEqual(self.data, self.path.read_bytes())
        self.assertEqual(self.calls.count('WriteToFile'), 2)
        dest = self.job['dest']
        self.files = [pb.CloudDriveFile(fullPathName=dest, isCloudFile=True, size=len(self.data))]
        self.assertEqual(self.process(), c.VISIBLE)
        self.tasks = [pb.UploadFileInfo(destPath=dest, size=len(self.data), statusEnum=5)]
        self.assertEqual(self.process(), c.VISIBLE)
        self.files[0].fileHashes[2] = hashlib.sha1(self.data).hexdigest()
        self.assertEqual(self.process(), c.DONE)
        self.assertEqual(self.calls.count('CreateFile'), 1)

    def test_finished_task_gone(self):
        self.assertEqual(self.process(), c.CHECK)
        self.job['scope'] = self.scope
        self.files = [pb.CloudDriveFile(fullPathName=self.scope + self.job['dest'], size=len(self.data),
                                       isCloudFile=True, fileHashes={2: self.job['sha1'].upper()})]
        self.assertEqual(self.process(), c.DONE)
        self.assertEqual(self.calls.count('CreateFile'), 1)

    def test_without_transfer_access(self):
        self.rpc_errors['GetUploadFileList'] = grpc.StatusCode.PERMISSION_DENIED
        self.assertEqual(self.process(), c.CHECK)
        f = pb.CloudDriveFile(fullPathName=self.job['dest'], size=len(self.data), isCloudFile=True, isLocal=True)
        self.files = [f]
        self.assertEqual(self.process(), c.CHECK)
        f.isLocal = False
        self.assertEqual(self.process(), c.VISIBLE)
        f.fileHashes[2] = '0' * 40
        self.assertEqual(self.process(), c.FAIL)
        self.assertEqual(self.calls.count('CreateFile'), 1)

    def test_active_not_complete(self):
        self.assertEqual(self.process(), c.CHECK)
        self.files = [pb.CloudDriveFile(fullPathName=self.job['dest'], size=len(self.data),
                                       isCloudFile=True, fileHashes={2: self.job['sha1']})]
        self.tasks = [pb.UploadFileInfo(destPath=self.job['dest'], size=len(self.data), statusEnum=3)]
        self.assertEqual(self.process(), c.CHECK)

    def test_remote_failure(self):
        self.tasks = [pb.UploadFileInfo(destPath=self.job['dest'], statusEnum=9)]
        self.assertEqual(self.process(), c.FAIL)
        self.q.retry(self.job['id'])
        self.assertEqual(self.process(), c.FAIL)
        self.assertEqual(self.calls.count('CreateFile'), 1)

    def test_restart_and_disconnect(self):
        self.rpc_errors['WriteToFile'] = grpc.StatusCode.UNAVAILABLE
        self.assertEqual(self.process(), c.CHECK)
        self.q.update(self.job, state=c.SENDING)
        self.q = c.Queue(self.base)
        self.job = self.q.jobs[self.job['id']]
        self.assertFalse(self.q.add(*self.args))
        self.assertEqual(self.process(), c.CHECK)
        self.assertEqual(self.calls.count('CreateFile'), 1)

    def test_permissions(self):
        for code in (grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED,
                     grpc.StatusCode.RESOURCE_EXHAUSTED):
            self.rpc_errors['GetSubFiles'] = code
            self.assertEqual(self.process(), c.FAIL)
        self.rpc_errors = {'GetUploadFileList': grpc.StatusCode.PERMISSION_DENIED}
        self.assertEqual(self.process(), c.CHECK)

    def test_timeout(self):
        self.rpc_errors['GetSubFiles'] = grpc.StatusCode.DEADLINE_EXCEEDED
        self.assertEqual(self.process(), c.FAIL)
        self.assertEqual(len(self.calls), 3)

    def test_collision(self):
        self.files = [pb.CloudDriveFile(name=self.job['dest'].split('/')[-1])]
        self.assertEqual(self.process(), c.FAIL)
        self.assertNotIn('CreateFile', self.calls)

    def test_replace(self):
        self.path.rename(self.base / 'first.mp4')
        self.path.write_bytes(b'a' * (1024 * 1024 + 5))
        self.assertEqual(self.process(), c.FAIL)
        self.assertFalse(self.calls)

    def test_paths(self):
        for part in ('..', '.', 'a/b', '\\b', 'E:', '/tmp', 'x.'):
            with self.assertRaises(c.Problem):
                c.join('/目标', part)
        for url in ('http://example.com', 'http://127.0.0.1@evil', 'http://127.0.0.1/path'):
            with self.assertRaises(c.Problem):
                c.endpoint(url)
        temp = self.base / 'demo.part'
        temp.write_bytes(b'x')
        with self.assertRaises(c.Problem):
            c.identity(temp)

    def test_events(self):
        win = Mock(history=None, _batch_done=0)
        win.settings.notify_done = False
        win.cd2_target.return_value = self.args[-2:]
        task = SimpleNamespace(cd2_target=self.args[-2:], cloud=False)
        for state in (core.MERGING, core.CANCELED, core.EXISTS, core.FAILED, core.DONE):
            task.status = state
            gui.MainWindow._on_status_changed(win, task, core.RUNNING)
        gui.MainWindow._on_status_changed(win, task, core.DONE)
        win.cloud_upload_task.assert_called_once_with(task)
        sub = self.path.with_suffix('.zh.srt')
        sub.write_bytes(b'sub')
        self.path.with_suffix('.jpg').write_bytes(b'cover')
        from app.task_files import signature
        outputs = [dict(path=str(p), stamp=signature(str(p))) for p in (self.path, sub, self.path.with_suffix('.jpg'))]
        win = SimpleNamespace(settings=config.Settings())
        win._cd2_outputs = gui.MainWindow._cd2_outputs.__get__(win)
        for path in gui.MainWindow._with_sidecars(win, self.path, outputs):
            self.q.add(path, *self.args[1:])
        self.assertEqual(len(self.q.rows()), 2)

    def test_clear_backup_records(self):
        from app import backup, manifest
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication(['test', '-platform', 'offscreen'])
        win = SimpleNamespace(cd2_queue=self.q, settings=config.Settings(cd2_url=self.url), use_cd2=True,
                              bridge=gui.Bridge(), backup_shortcuts={}, notify=Mock(), _page_header=lambda *a: gui.QWidget())
        self.q.update(self.job, state=c.DONE, root='/', scope=self.scope, dest=c.archive.BASE+'/test.mp4', sha1='a'*40)
        for i, state in enumerate((c.WAIT, c.SENDING, c.CHECK, c.FAIL, c.DONE)):
            j = dict(self.job, id=str(i), state=state, path=str(self.base / f'other{i}.mp4'))
            self.q.jobs[j['id']] = j
            self.q.update(j)
        before = manifest.snapshot(self.q.rows(), self.url, self.scope)
        page = backup.BackupPage(win)
        page.refresh()
        with patch.object(gui.ui, 'confirm', return_value=True):
            page.table.topLevelItem(0).setSelected(True)
            page.clear_history.click()
            self.assertEqual(len(page.shown), 5)
            page.find.setText('演示')
            page.clear_history.click()
            page.find.clear()
            self.assertEqual(len(page.shown), 4)
            page.clear_history.click()
            self.assertEqual({j['state'] for j in page.shown.values()}, {c.WAIT,c.SENDING,c.CHECK})
            q = c.Queue(self.base)
            self.assertEqual(sum(bool(j.get('history_hidden')) for j in q.rows()), 3)
            self.assertEqual(manifest.snapshot(q.rows(), self.url, self.scope), before)
            self.assertFalse(backup.inventory([dict(filepath=str(self.path),id=1)], q.rows(), self.url, '/', self.scope))
            page.filter.setCurrentIndex(page.filter.findData('hidden'))
            self.assertEqual(len(page.shown), 3)
            page.clear_history.click()
            self.assertFalse(page.shown)
            page.filter.setCurrentIndex(0)
            self.assertEqual(len(page.shown), 6)
        self.assertTrue(self.path.exists())
        self.assertFalse(self.calls)

    def test_clear_stale_and_failed_write(self):
        self.q.update(self.job, state=c.FAIL)
        stale = self.q.rows()
        self.q.retry(self.job['id'])
        self.assertEqual(self.q.set_history_hidden(stale, True), 0)
        self.q.update(self.job, state=c.DONE)
        with patch.object(self.q, '_save_jobs', side_effect=OSError), self.assertRaises(OSError):
            self.q.set_history_hidden(self.q.rows(), True)
        self.assertFalse(self.job.get('history_hidden'))

    def test_open_writer(self):
        with self.path.open('ab'):
            with self.assertRaises(c.Temporary):
                with c.locked(self.path, self.job['identity']):
                    raise AssertionError('active writer accepted')
        self.assertFalse(self.calls)

    def archive_job(self):
        self.q = c.Queue(self.base / 'archive')
        self.meta = c.archive.metadata('B站', '标题', '甲/乙', '1080p', {'id': 'BV11x411K7CN_p3', 'uid': '42'})
        self.meta['managed'] = True
        self.q.add(self.path, ['old'], 'task:1', self.url, '/', (self.path.stem, 'bundle'), self.scope, self.meta)
        self.job = next(iter(self.q.jobs.values()))
        self.sha = hashlib.sha1(self.path.read_bytes()).hexdigest()
        self.expected = c.archive.BASE + '/B站/甲_乙 [UID-42]/P003 - 标题 [BV11x411K7CN] [1080p].mp4'

    def test_archive_layout(self):
        self.archive_job()
        self.q.process(self.job, threading.Event())
        self.assertEqual(self.job['dest'], self.expected)
        self.assertEqual(self.data, self.path.read_bytes())
        renamed = dict(self.meta, author='新昵称')
        self.assertEqual(c.archive.folder(renamed, self.q.rows(), self.url, self.scope)[-1], '甲_乙 [UID-42]')
        self.assertEqual(c.archive.folder(dict(renamed, uid=''), [], self.url, self.scope)[-1], '未识别作者')
        self.assertEqual(c.archive.clean('CON.'), '_CON')
        self.assertTrue(c.archive.inside(self.expected))
        self.assertFalse(c.archive.inside(c.archive.BASE + '/../其他/xx'))
        self.assertFalse(c.archive.inside(c.archive.BASE + '备份/a.mp4'))

    def test_archive_package(self):
        self.archive_job()
        self.meta['burned'] = True
        sub = self.path.with_suffix('.zh.srt')
        sub.write_bytes(b'sub')
        self.q.add(sub, [], 'task:1', self.url, '/', (self.path.stem, 'bundle'), self.scope, self.meta)
        with patch('app.library_ui.probe', return_value={'subtitle': True, 'cover': True}):
            self.q.process(self.job, threading.Event())
        dest = self.job['dest']
        self.assertEqual(dest, self.expected)
        self.assertTrue(self.job['media']['subtitle'] and self.job['media']['cover'])
        self.assertTrue(self.job['archive']['burned'])
        self.job = list(self.q.jobs.values())[1]
        self.data.clear()
        self.q.process(self.job, threading.Event())
        self.assertEqual(self.job['dest'], dest[:-4] + '.zh.srt')
        self.assertEqual(self.data, b'sub')

    def test_archive_reuse(self):
        self.archive_job()
        old = c.archive.BASE + '/B站/2026-12/old.mp4'
        self.q.index = dict(url=self.url, scope=self.scope, files=[[self.path.stat().st_size, self.sha, p]
                            for p in ['/其他/private.mp4', old]])
        self.files = [pb.CloudDriveFile(fullPathName=self.scope + old, isCloudFile=True,
                                      size=self.path.stat().st_size, fileHashes={2:self.sha})]
        self.q.process(self.job, threading.Event())
        self.assertEqual((self.job['state'], self.job['dest'], self.job['planned']), (c.DONE, self.expected, self.expected))
        self.assertTrue(self.job['reused'])
        self.assertEqual(self.files[0].fullPathName, self.scope + self.expected)
        self.assertEqual(self.calls.count('MoveFile'), 1)
        self.assertIn('RenameFile', self.calls)
        self.assertNotIn('CreateFile', self.calls)
        self.assertNotIn('/其他', self.listed)

    def stage_conflict(self):
        self.archive_job()
        self.files = [pb.CloudDriveFile(fullPathName=self.scope + self.expected, isCloudFile=True,
                                      size=self.path.stat().st_size, fileHashes={2:'a'*40})]
        self.q.process(self.job, threading.Event())
        self.assertEqual(self.job['state'], c.CHECK, self.job['note'])
        self.assertNotIn('MoveFile', self.calls)
        self.assertIn('归档中转', self.job['dest'])
        self.files.append(pb.CloudDriveFile(fullPathName=self.scope + self.job['dest'], isCloudFile=True,
                                           size=len(self.data), fileHashes={2:self.sha}))

    def test_archive_conflict(self):
        self.stage_conflict()
        self.q.process(self.job, threading.Event())
        self.assertEqual(self.job['state'], c.DONE, self.job['note'])
        self.assertEqual(self.job['dest'], self.expected)
        self.assertEqual(len(self.files), 1)
        self.assertEqual(self.files[0].fileHashes[2], self.sha)
        self.assertEqual(self.calls.count('MoveFile'), 1)

    def test_archive_race(self):
        self.stage_conflict()
        self.files[0].fileHashes[2] = 'b'*40
        self.q.process(self.job, threading.Event())
        self.assertEqual(self.job['state'], c.FAIL)
        self.assertNotIn('MoveFile', self.calls)
        self.assertEqual(len(self.files), 2)

    def test_disposition(self):
        sample = self.base / 'generated-only.mp4'
        sample.write_bytes(b'temporary content')
        with c.locked(sample, c.identity(sample), deleting=True) as src:
            self.assertEqual(src.read(), b'temporary content')
            c.archive_ops.delete_verified(src)
        self.assertFalse(sample.exists())

    def test_manifest_publish_and_pull(self):
        import io
        import json
        from app import manifest as m
        self.archive_job()
        self.job.update(state=c.DONE, dest=self.expected, sha1=self.sha, media={'vc':'hevc', 'rate':123},
                        archive=dict(self.meta, source={'pub':1, 'desc':'简介', 'token':'fake-only'},
                                     download_identity=[1,2,3,4], download_time=456))
        self.q.settings = config.Settings(cd2_sync_metadata=True)
        remote = {}
        client = Mock()
        client.scoped_root.return_value = self.scope
        client.prepare.side_effect = lambda root, parts, name, scope: c.join(root,*parts)

        def listing(parent):
            return [pb.CloudDriveFile(name=p.rsplit('/',1)[1], fullPathName=self.scope+p, size=len(b),
                                      isCloudFile=True, fileHashes={2:hashlib.sha1(b).hexdigest()})
                    for p,b in remote.items() if p.rsplit('/',1)[0] == parent]

        def rpc(method, req, reply):
            if method == 'GetDownloadUrlPath':
                return pb.DownloadUrlPathInfo(downloadUrlPath='/static/data')
            self.assertEqual(method,'MoveFile')
            path = req.theFilePaths[0]
            remote[req.destPath + '/' + path.split('/')[-1]] = remote.pop(path)
            return pb.FileOperationResult(success=True)

        client.files.side_effect = listing
        client.call.side_effect = rpc
        client.send.side_effect = lambda parent,name,src,*a: remote.update({parent+'/'+name:src.read()})
        client.verify.side_effect = lambda row: (c.DONE if hashlib.sha1(remote[row['dest']]).hexdigest()
                                                  == row['sha1'] else c.CHECK, '')
        stop = Mock(is_set=Mock(return_value=False), wait=Mock(return_value=False))
        with patch.object(c,'Client',return_value=client):
            self.assertIn('已同步', m.sync(self.q, self.url, self.scope, stop))
            data = next(iter(remote.values()))
            self.assertNotIn(b'fake-only', data)
            self.assertNotIn(b'download_',data)
            self.assertNotIn(str(self.base).encode(),data)
            item = json.loads(data)['files'][0]
            self.assertEqual(item['media']['vc'],'hevc')
            self.assertEqual(item['source']['desc'],'简介')
            self.assertEqual(item['path'], self.expected)
            self.assertIn('已同步', m.sync(self.q, self.url, self.scope, stop))
            self.job['media']['rate'] = 999
            self.assertIn('等待', m.sync(self.q, self.url, self.scope, stop))
            self.assertEqual(client.send.call_count,1)
            self.q.next_manifest = 0
            self.assertIn('已同步', m.sync(self.q, self.url, self.scope, stop))
            self.assertEqual(client.send.call_count,2)
            self.assertEqual(len(remote),1)
            remote.clear()
            self.assertIn('已同步', m.sync(self.q, self.url, self.scope, stop, force=True))
            self.assertEqual(client.send.call_count,3)
            self.assertEqual(len(remote),1)
            with patch.object(m.http.client,'HTTPConnection') as http:
                response = io.BytesIO(next(iter(remote.values())))
                response.status = 200
                http.return_value.getresponse.return_value = response
                m.pull(self.q, self.url, self.scope, stop)
                m.pull(self.q, self.url, self.scope, stop)
                self.assertEqual(http.call_count,1)
                self.assertEqual(next(m.hints(self.q,self.url,self.scope))['media']['rate'],999)
                self.assertFalse(list(m.hints(self.q,self.url,'/其他')))

    def test_archive_recover_rename(self):
        self.archive_job()
        old = c.archive.BASE + '/B站/2026-12/old.mp4'
        self.job.update(dest=old, state=c.DONE, reused=True, sha1=self.sha, planned=self.expected, started=True)
        self.files = [pb.CloudDriveFile(fullPathName=self.scope+old, isCloudFile=True,
                                       size=self.path.stat().st_size, fileHashes={2:self.sha})]
        self.q.arrange(self.job['id'])
        self.rpc_errors['MoveFile'] = grpc.StatusCode.PERMISSION_DENIED
        stop = Mock(is_set=Mock(return_value=False),wait=Mock(return_value=False))
        self.q.process(self.job,stop)
        self.assertEqual(self.job['state'],c.FAIL)
        self.rpc_errors.clear()
        q = c.Queue(self.base/'archive')
        row = q.jobs[self.job['id']]
        q.retry(row['id'])
        q.process(row,stop)
        self.assertEqual(row['state'],c.DONE,row['note'])
        self.assertEqual(row['dest'],self.expected)
        self.assertEqual(self.calls.count('RenameFile'),1)
        self.assertNotIn('CreateFile',self.calls)

    def test_archive_scan(self):
        self.archive_job()
        self.files = [pb.CloudDriveFile(fullPathName=self.scope + path, name=path.split('/')[-1],
                      isCloudFile=True, size=10, fileHashes={2:self.sha}) for path in
                      (c.archive.BASE + '/one.mp4', '/其他/two.mp4', c.archive.BASE + '/../three.mp4')]
        self.q.rebuild_index(self.url, self.scope)
        self.assertEqual(self.listed, [c.archive.BASE])
        self.assertEqual(c.Queue(self.base / 'archive').index['files'], [[10, self.sha, c.archive.BASE + '/one.mp4']])

    def test_archive_limit(self):
        self.archive_job()
        self.q.settings = s = config.Settings(cd2_url=self.url, cloud_service='cd2', download_dir=str(self.base),
                                             cd2_limit_gib=10)
        s.cd2_scope = self.scope
        client = Mock()
        client.scoped_root.return_value = self.scope
        client.verify.return_value = c.DONE, ''
        stop = threading.Event()
        stop.wait = Mock(return_value=False)
        jobs = {}
        for i in range(4):
            key = str(i)
            jobs[key] = dict(self.job, id=key, path=str(self.base / (key + '.mp4')), identity=[1,2,5*1024**3,4],
                             created=i, sha1=self.sha, bundle_id=key, state=c.DONE if i else c.CHECK)
        self.q.jobs = jobs
        with patch.object(c, 'identity', return_value=jobs['1']['identity']), patch.object(c, 'locked'), \
                patch.object(c.archive, 'digest_of', return_value=self.sha), \
                patch.object(c.archive_ops, 'delete_verified') as delete:
            def trim():
                c.archive_ops.trim(self.q, client, self.url, self.scope, stop)
            trim()
            delete.assert_not_called()
            s.cd2_delete_over_limit = True
            client.verify.return_value = c.VISIBLE, ''
            trim()
            delete.assert_not_called()
            client.verify.return_value = c.DONE, ''
            trim()
            self.assertEqual([k for k,j in jobs.items() if j.get('deleted')], ['1','2'])
            trim()
            self.assertEqual(delete.call_count, 2)

    def test_real_local_archive(self):
        import functools
        import http.server
        import subprocess
        from app.library_ui import probe
        ff = str(Path(config.ffmpeg_dir()) / 'ffmpeg.exe')
        for source, name in [('testsrc=duration=1:size=320x180:rate=24', 'demo.mp4'),
                             ('color=c=blue:s=160x90:d=0.04', 'poster.jpg')]:
            subprocess.run([ff, '-loglevel', 'error', '-f', 'lavfi', '-i', source, '-pix_fmt', 'yuv420p',
                            str(self.base / name)], check=True)
        (self.base / 'cc.srt').write_text('1\n00:00:00,000 --> 00:00:00,900\n测试字幕\n', encoding='utf8')
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(
            http.server.SimpleHTTPRequestHandler, directory=str(self.base)))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = 'http://127.0.0.1:%d/' % server.server_port
        s = config.Settings(cloud_service='cd2', connections=1)
        info = dict(id='BV11x411K7CN_p3', title='标题|第 3 集', uploader='甲/乙', uploader_id='42',
                    url=url+'demo.mp4', webpage_url=url+'demo.mp4', thumbnail=url+'poster.jpg',
                    ext='mp4', vcodec='avc1', acodec='none', format_id='1', extractor='generic',
                    extractor_key='Generic', subtitles={'zh-Hans':[dict(ext='srt',url=url+'cc.srt')]})
        option = core.QualityOption(label='180p', tag='180p', kind='video', format='1', streams=[('1',0)])
        video = core.ParsedVideo(url=info['url'], title=info['title'], platform='B站', uploader=info['uploader'],
                                 duration=1, info=info, options=[option])
        task = core.DownloadTask(video, option, str(self.base / '下载'))
        core.DownloadManager(lambda:s, lambda _:None, print)._download(task)
        path = Path(task.filepath)
        expected = '链接解析下载器/视频分区/B站/甲_乙 [UID-42]/P003 - 标题_第 3 集 [BV11x411K7CN] [180p].mp4'
        self.assertEqual(path.relative_to(task.out_dir).as_posix(), expected)
        media = probe(task.filepath)
        self.assertTrue(media.get('cover') and media.get('subtitle'), media)
        self.assertEqual(list(path.parent.iterdir()), [path])
        def video_digest(p):
            return subprocess.check_output([ff,'-v','error','-i',str(p),'-map','0:v:0','-c','copy',
                                            '-f','hash','-hash','sha256','-'])
        self.assertEqual(video_digest(path),video_digest(self.base/'demo.mp4'))
        self.q = c.Queue(self.base / 'local_archive')
        from app.cloud_ui import CloudMixin
        win = CloudMixin()
        s.cd2_configured, s.cd2_url, s.cd2_scope = True, self.url, self.scope
        win.cd2_queue, win.settings = self.q, s
        win.notify, win._cloud_refresh_task = Mock(), Mock()
        win.cloud_upload_task(task)
        self.assertEqual(len(self.q.rows()), 1)
        self.job = next(iter(self.q.jobs.values()))
        self.q.process(self.job, threading.Event())
        self.assertEqual(self.job['dest'], '/'+expected)
        self.assertEqual(self.data, path.read_bytes())

    def test_migrate_archive_settings(self):
        import json
        path = self.base / 'settings.json'
        path.write_text(json.dumps(dict(cloud_service='cd2', cd2_configured=True, cd2_sync_metadata=False,
                                       embed_subs=False, save_cover=True, save_danmaku=True, burn_danmaku=True)))
        with patch.object(config,'CONFIG_PATH',str(path)):
            s = config.Settings.load()
            self.assertTrue(s.cd2_sync_metadata and s.embed_cover and s.embed_subs and s.save_subs)
            self.assertFalse(s.save_cover or s.save_danmaku or s.burn_danmaku)
            s.cd2_sync_metadata = s.embed_subs = False
            s.save()
            s = config.Settings.load()
            self.assertFalse(s.cd2_sync_metadata or s.embed_subs)

    def test_bundle(self):
        self.q = c.Queue(self.base / 'bundle')
        sub = self.path.with_suffix('.zh.srt')
        sub.write_bytes(b'sub')
        win = SimpleNamespace(use_cd2=True, cd2_queue=self.q, notify=Mock(),
                              settings=config.Settings(cd2_url=self.url, cd2_configured=True, cd2_keep_local=False))
        paths = [str(self.path), str(sub)]
        gui.MainWindow._cloud_add(win, paths, lambda path: ['视频'], '演示', 'task:3')
        video, captions = self.q.rows()
        self.assertEqual(video['dest'][:-4] + '.zh.srt', captions['dest'])
        self.job = next(iter(self.q.jobs.values()))
        self.test_transfer_confirmation()
        self.assertTrue(sub.exists())

    def test_scoped_root(self):
        client = c.Client(self.url)
        self.addCleanup(client.channel.close)
        self.assertEqual(client.scoped_root(), '/115/临时')
        client.call = Mock(return_value=pb.TokenInfo(rootDir='/'))
        with self.assertRaises(c.Problem):
            client.prepare('/', [], 'test.txt')
        client.call.assert_called_once()
        client.call.return_value = pb.TokenInfo(rootDir='/115/临时')
        self.assertEqual(client.scoped_root(), '/115/临时')

    def test_no_token_forwarding(self):
        with self.assertRaises(c.Problem):
            c.token_for('https://other.example')

    def test_directory_controls(self):
        import time
        from PySide6.QtCore import QObject, Signal
        from PySide6.QtWidgets import (QApplication, QLineEdit, QListWidget, QLabel,
                                       QPushButton, QWidget)
        from app.cd2_ui import add_controls

        class Bridge(QObject):
            ui_call = Signal(object)

        app = QApplication.instance() or QApplication(['test', '-platform', 'offscreen'])
        host = QWidget()
        self.addCleanup(host.close)
        self.scope = '/115open/视频备份/bilibili'
        self.directories = {'/', '/中文'}
        self.files = [pb.CloudDriveFile(name='中文', isDirectory=True)]
        settings = config.Settings(cd2_url=self.url, cd2_configured=True)
        bridge = Bridge()
        bridge.ui_call.connect(lambda fn: fn())
        win = Mock(settings=settings, bridge=bridge, cd2_queue=None)
        status = QLabel()
        status.set_status = lambda text, **kw: status.setText(text)
        panel = Mock(win=win, s=settings)

        def row(layout, title, desc, control=None, **kwargs):
            if control is not None:
                layout.addWidget(control)
            return status

        panel._row.side_effect = row
        panel._toggle.side_effect = lambda key: QPushButton()
        from PySide6.QtWidgets import QSpinBox
        panel._spin.side_effect = lambda *a: QSpinBox()
        add_controls(panel, host)
        self.assertEqual(len([x for x in host.findChildren(QLineEdit) if not isinstance(x.parent(), QSpinBox)]), 2)
        self.assertFalse(host.findChildren(QListWidget))

        def click(title):
            next(b for b in host.findChildren(QPushButton) if b.text() == title).click()
            limit = time.monotonic() + 3
            while '正在' in status.text() and time.monotonic() < limit:
                app.processEvents()
                time.sleep(.01)

        address, secret = [x for x in host.findChildren(QLineEdit) if not isinstance(x.parent(), QSpinBox)]
        self.assertEqual(secret.text(), 'fake-only')
        self.assertEqual(secret.echoMode(), QLineEdit.Password)
        self.assertNotIn('fake-only', secret.displayText())
        eye = secret.actions()[0]
        eye.trigger()
        self.assertEqual(secret.echoMode(), QLineEdit.Normal)
        eye.trigger()
        self.assertEqual(secret.echoMode(), QLineEdit.Password)
        address.setText('https://example.org')
        self.assertEqual(secret.text(), '')
        address.setText(self.url)
        self.assertEqual(secret.text(), 'fake-only')
        secret.clear()
        click('测试连接')
        self.assertEqual(self.listed, [])
        secret.setText('fake-only')
        click('测试连接')
        self.assertEqual(self.listed, ['/'])
        self.scope = '/115open/新目录'
        with patch.object(c, 'save_token') as save:
            click('保存连接')
            save.assert_called_once()
            self.assertEqual(self.listed, ['/', '/'])
            self.assertEqual(settings.cd2_scope, self.scope)
            self.assertTrue(settings.cd2_configured)
            self.assertFalse(hasattr(settings, 'cd2_root'))
            self.scope = '/'
            click('保存连接')
            save.assert_called_once()

    def test_tag_after_style_change(self):
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication(['test', '-platform', 'offscreen'])
        tag = gui.PlatformTag('BilibiliCheese')
        tag.setStyleSheet('font-size: 17px')
        tag.ensurePolished()
        self.assertGreaterEqual(tag.width(), 19 + tag.fontMetrics().horizontalAdvance(tag.name) + 8)

    def test_partial_cleanup_boundaries(self):
        task = SimpleNamespace(status=core.PAUSED, _expected_name=str(self.base / '课1.mp4'),
                               option=SimpleNamespace(streams=[], format=''))
        first, other = self.base / '课1.mp4.part', self.base / '课10.mp4.part'
        task.files = core.DownloadTask(SimpleNamespace(), SimpleNamespace(size=0), str(self.base)).files
        task._settled = threading.Event()
        first = Path(task.files.temp(str(first.with_suffix(''))) + '.part')
        first.touch()
        other.touch()
        task.files.collect()
        core.DownloadManager(None, Mock(), None).cancel(task)
        self.assertFalse(first.exists())
        self.assertTrue(other.exists())

    def test_batch_cancel(self):
        from PySide6.QtWidgets import QApplication, QWidget, QListWidget, QPushButton
        from PySide6.QtCore import Qt
        app = QApplication.instance() or QApplication(['test', '-platform', 'offscreen'])
        manager = core.DownloadManager(None, Mock(), None)
        states = [core.PAUSED] * 79 + [core.QUEUED, core.RUNNING, core.DONE, core.EXISTS, core.CANCELED]
        manager.tasks = [SimpleNamespace(id=i, status=s, video=SimpleNamespace(title=str(i)),
                                         _expected_name='', _stop=None, _settled=threading.Event(), files=Mock()) for i, s in enumerate(states)]
        win = SimpleNamespace(central=QWidget(), manager=manager, pan_batches={}, notify=Mock())
        def choose(dialog):
            listing = dialog.findChild(QListWidget)
            self.assertEqual(listing.count(), 81)
            next(b for b in dialog.findChildren(QPushButton) if b.text() == '全选').click()
            self.assertTrue(all(listing.item(i).checkState() == Qt.Checked for i in range(81)))
            listing.item(80).setCheckState(Qt.Unchecked)
            manager.tasks[1].status = core.DONE
            return 'cancel'
        with patch.object(gui.ui.Dialog, 'exec', choose):
            gui.MainWindow._batch_cancel(win)
        self.assertEqual(sum(t.status == core.CANCELED for t in manager.tasks), 79)
        self.assertEqual(manager.tasks[1].status, core.DONE)
        self.assertEqual(manager.tasks[80]._stop, 'cancel')
        self.assertEqual(manager.tasks[81].status, core.DONE)
        self.assertEqual(manager.tasks[82].status, core.EXISTS)

    def test_history_cover_offline(self):
        from app import widgets
        from PySide6.QtGui import QImage
        path = self.path.with_suffix('.jpg')
        img = QImage(128, 72, QImage.Format_RGB32)
        img.fill(0xffccdd)
        self.assertTrue(img.save(str(path)))
        with patch.object(widgets.subprocess, 'run') as run:
            self.assertFalse(widgets.local_preview(str(self.path)).isNull())
            run.assert_not_called()
        from app.history import History
        db = History(self.base / 'covers.db')
        self.addCleanup(db.conn.close)
        db.add_record('course:1', '课程', 'BilibiliCheese', '', '', '1080p', str(self.path), 10)
        self.assertEqual(db.recent()[0]['vkey'], 'course:1')

    def test_legacy_config_uses_token_only(self):
        path = self.base / 'legacy.json'
        path.write_text('{"cd2_root":"/old/folder","cd2_scope":"/previous","cloud_service":"cd2"}')
        with patch.object(config, 'CONFIG_PATH', str(path)):
            settings = config.Settings.load()
            self.assertTrue(settings.cd2_configured)
            self.assertEqual(settings.cd2_scope, '')
            settings.cd2_scope = self.scope
            settings.save()
            saved = path.read_text('utf8')
            self.assertNotIn('cd2_scope', saved)
            self.assertNotIn('cd2_root', saved)

    def test_cloud_match_must_be_unique_and_exact(self):
        self.assertEqual(self.process(), c.CHECK)
        f = pb.CloudDriveFile(fullPathName='/other' + self.job['dest'], size=len(self.data),
                              isCloudFile=True, fileHashes={2: self.job['sha1']})
        self.files = [f]
        self.assertEqual(self.process(), c.CHECK)
        f.fullPathName = self.job['dest']
        self.files.append(f)
        self.assertEqual(self.process(), c.CHECK)
        self.files.pop()
        f.size -= 1
        self.assertEqual(self.process(), c.CHECK)
        self.assertEqual(self.calls.count('CreateFile'), 1)

    def test_follow_token(self):
        import time
        self.directories = {'/', '/视频'}
        self.job = dict(self.job, dest=self.job['dest'][len('/测试'):])
        seen = []
        self.q.start(self.url, lambda scope, stop: seen.append(scope))
        try:
            deadline = time.monotonic() + 4
            while self.q.rows()[0]['state'] != c.CHECK and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertEqual(seen, [self.scope])
            row = self.q.rows()[0]
            self.assertEqual((row['root'], row['scope']), ('/', self.scope))
            self.assertEqual(self.calls.count('CreateFile'), 1)
            self.assertNotIn('/测试', self.listed)
            self.q.confirm(row['id'])
            self.assertEqual(c.Queue(self.base).rows()[0]['state'], c.CONFIRMED)
        finally:
            self.q.close()
            self.q.thread.join(3)

    def test_retry_old_directory(self):
        self.directories = {'/', '/视频'}
        self.assertEqual(self.process(), c.FAIL)
        self.assertFalse(self.job['started'])
        self.q.retarget(self.job['id'], self.url, '/')
        self.job = self.q.rows()[0]
        self.assertEqual(self.job['root'], '/')
        self.assertFalse(self.q.add(self.path, ['视频'], 'task:1', self.url, '/'))
        self.job = self.q.jobs[self.job['id']]
        self.assertEqual(self.process(), c.CHECK)
        self.assertEqual(self.job['sent'], self.path.stat().st_size)
        with self.assertRaises(c.Problem):
            self.q.retarget(self.job['id'], self.url, '/other')

    def test_scope_change_blocks_write(self):
        self.job['scope'] = '/115/原目录'
        self.assertEqual(self.process(), c.FAIL)
        self.assertNotIn('CreateFile', self.calls)
        self.assertIn('令牌根目录', self.job['note'])

    def test_backup_inventory(self):
        from app.backup import inventory
        h = dict(filepath=str(self.path), id=1, size=self.path.stat().st_size, title='课程')
        self.assertEqual(len(inventory([h], [], self.url, '/测试')), 1)
        self.assertFalse(inventory([h], self.q.rows(), self.url, '/测试'))
        self.assertTrue(inventory([h], self.q.rows(), self.url, '/其他'))
        self.path.write_bytes(b'new')
        self.assertTrue(inventory([h], self.q.rows(), self.url, '/测试'))

    def test_v7_upgrade(self):
        from app.history import History
        path = self.base / 'upgrade.db'
        db = History(path)
        rid = db.add_record('course:1', '课', 'BilibiliCheese', '作者', '', '1080p', str(self.path), 123)
        section = db.create_section('个人分类')
        db.move([rid], section)
        db.conn.execute('ALTER TABLE downloads DROP COLUMN meta')
        db.conn.execute("DELETE FROM sections WHERE platform IN ('channels','pikpak')")
        db.conn.execute('PRAGMA user_version=7')
        db.conn.commit()
        db.conn.close()
        db = History(path)
        self.addCleanup(db.conn.close)
        self.assertEqual(db.record(rid)['vkey'], 'course:1')
        self.assertEqual(db.record(rid)['section_id'], section)
        self.assertEqual(db.conn.execute('PRAGMA user_version').fetchone()[0], 10)
        self.assertTrue({'channels', 'pikpak'} <= {s['platform'] for s in db.sections()})
        new = db.add_record('channels:2', '视频', '视频号', '作者', '', '720p', '', 123, meta={'author':'作者'})
        self.assertEqual(db.details([new])[new]['author'], '作者')

    def test_course_section(self):
        h = gui.History(str(self.base / 'demo.db'))
        self.addCleanup(h.conn.close)
        h.add_record('course', '课程', 'BilibiliCheese', '', '', '1080p', str(self.path), 1)
        section = next(s for s in h.sections() if s['platform'] == 'bilibili')
        self.assertEqual(h.count(section['id']), 1)

    def test_permission_hint(self):
        client = c.Client(self.url)
        self.addCleanup(client.channel.close)
        client.permissions = pb.TokenPermissions(allow_list=True, allow_create_folder=True,
                                                 allow_create_file=True, allow_write=True)
        self.assertIn('获取传输任务', client.permission_note())
        client.permissions.allow_get_transfer_tasks = True
        self.assertNotIn('未授权', client.permission_note())

    def test_target_identity(self):
        from app.backup import at_target
        self.assertFalse(self.q.add(*self.args[:-1], '/', scope='/测试'))
        self.assertTrue(self.q.add(*self.args[:-1], '/', scope='/其他'))
        new = self.q.rows()[-1]
        self.assertFalse(at_target(new, self.url, '/', '/测试'))
        self.assertTrue(at_target(new, self.url, '/', '/其他'))

    def test_transfer_modes(self):
        self.assertEqual(self.process(), c.CHECK)
        self.tasks = [pb.UploadFileInfo(destPath=self.job['dest'], size=len(self.data),
                                        transferedBytes=123, statusEnum=3)]
        self.assertEqual(self.process(), c.CHECK)
        from app.backup import group
        self.assertEqual(group(self.job), 'active')
        self.assertEqual(self.job['remote_bytes'], 123)
        self.assertFalse(self.job.get('instant'))
        self.tasks[0].statusEnum = 5
        self.tasks[0].status = '秒传成功'
        self.assertEqual(self.process(), c.CHECK)
        self.assertTrue(self.job.get('instant'))

    def test_auto_upload_service(self):
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication(['test', '-platform', 'offscreen'])

        class Window(gui.CloudMixin):
            settings = config.Settings(cloud_service='cd2', cd2_configured=True, cd2_url=self.url)
            bridge = gui.Bridge()
            cd2_queue = self.q
            cloud = None
            _open_settings = Mock()
            notify = Mock()

            def _toggle_setting(self, name, value):
                setattr(self.settings, name, value)

        win = Window()
        chip = win._cloud_chip(gui.Chip)
        win._cloud_sync_chip()
        chip.click()
        self.assertEqual(win.cd2_target(), self.url)
        self.assertFalse(win.settings.cloud_upload)
        win.settings.cloud_service = 'google'
        win._cloud_sync_chip()
        self.assertFalse(chip.isChecked())
        self.assertIsNone(win.cd2_target())
        chip.click()
        self.assertFalse(chip.isChecked())
        win._open_settings.assert_called_once_with('cloud')
        win.cloud = win.cloud_drive = Mock()
        chip.click()
        self.assertTrue(win.cloud_wanted())
        win.settings.cloud_service = 'cd2'
        win._cloud_sync_chip()
        chip.click()
        self.assertFalse(win.settings.cd2_upload)
        self.assertTrue(win.settings.cloud_upload)
        self.assertFalse(win.cloud_wanted())

    def test_live_progress(self):
        import time
        self.job = dict(self.job, dest=self.job['dest'][len('/测试'):])
        item = pb.UploadFileInfo(destPath=self.job['dest'], size=self.path.stat().st_size,
                                 statusEnum=3, transferedBytes=50)
        self.tasks = [item]
        self.q.start(self.url, lambda *_: None)

        def wait_for(key, value):
            deadline = time.monotonic() + 3.5
            while self.q.rows()[0].get(key) != value and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertEqual(self.q.rows()[0].get(key), value)
        try:
            wait_for('remote_bytes', 50)
            item.transferedBytes = 500
            wait_for('remote_bytes', 500)
            self.files = [pb.CloudDriveFile(fullPathName=item.destPath, size=item.size,
                          isCloudFile=True, fileHashes={2: hashlib.sha1(self.data).hexdigest()})]
            item.statusEnum = 5
            wait_for('state', c.DONE)
            calls = self.calls.count('GetUploadFileList')
            time.sleep(1.15)
            self.assertEqual(self.calls.count('GetUploadFileList'), calls)
            self.assertEqual(self.calls.count('CreateFile'), 1)
        finally:
            self.q.close()
            self.q.thread.join(3)

    def test_defaults(self):
        s = config.Settings()
        self.assertEqual(s.cloud_service, 'google')
        self.assertTrue(s.cd2_keep_local)
        self.assertFalse(s.cd2_upload)
        with patch.object(update_ui, 'installed_copy', return_value=True):
            self.assertFalse(update_ui.can_install(dict(digest='x', download='x', name='x-setup.exe')))


if __name__ == '__main__':
    unittest.main()
