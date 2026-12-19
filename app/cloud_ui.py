"""谷歌云盘备份的界面部分（混入 MainWindow，和 PanMixin 一样）。

入口（都只在配置了谷歌云盘、并连接了账号时出现）：
- 输入框下的「自动上传」开关：打开后，之后开始的下载（视频和网盘）下完会同时上传；
- 右键菜单「上传到谷歌云盘」：下载页的任务、已下载的视频、网盘批次——已经下好的文件随时补传；
- 上传进度显示在对应的任务 / 批次上（「云盘 45%」「已传到云盘」），全部传完弹一句提示。
上传任务按 group 归类：task:<任务ID>:<随机编号> / batch:<网盘批次ID> / rec:<下载记录ID>。
"""
import json
import logging
import os
import threading
import time

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtGui import QDesktopServices

from . import core, fsutil, gdrive, icons
from .task_files import batch_file_count, batch_paths, output_paths
from .theme import c

log = logging.getLogger(__name__)
_FLAGS_PATH = os.path.join(gdrive.DIR, 'batch_accounts.json')     # 开着「云盘」开关时开始的网盘批次


class _CloudSignals(QObject):
    changed = Signal(object)          # 上传任务有变化（后台线程 → 界面线程）
    login_done = Signal(str, str)     # (邮箱, 错误)


class CloudMixin:
    # ------------------------------------------------------------ 初始化
    def _cloud_init(self):
        self.cloud = None
        self.cloud_drive = None
        self.chip_cloud = None
        self.cd2_queue = None
        self.sync_cd2()
        self._cloud_sig = _CloudSignals()
        self._cloud_sig.changed.connect(self._cloud_on_change)
        self._cloud_attempted = set()
        self._cloud_flags = {}
        try:
            with open(_FLAGS_PATH, encoding='utf-8') as f:
                flags = json.load(f)
                if isinstance(flags, dict):        # 旧的批次号列表不知道是哪个账号
                    self._cloud_flags = flags
        except (OSError, ValueError):
            pass
        self._cloud_announced = set()
        self._cloud_rec_views = {}      # 下载记录 ID → [显示进度的函数]（侧边栏、已下载的视频列表）
        self._cloud_activate()

    @property
    def use_cd2(self):
        return self.settings.cloud_service == 'cd2'

    def cd2_target(self):
        s = self.settings
        if self.use_cd2 and s.cd2_upload and s.cd2_configured and self.cd2_queue:
            return s.cd2_url

    def sync_cd2(self):
        if self.cd2_queue:
            self.cd2_queue.close()
        if self.use_cd2:
            from .cd2 import Queue
            from PySide6.QtWidgets import QApplication
            if self.cd2_queue is None:
                try:
                    self.cd2_queue = Queue(on_change=self.bridge.backup_changed.emit)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    log.warning('CD2 队列无法读取，已暂停上传')
                    return
                QApplication.instance().aboutToQuit.connect(self.cd2_queue.close)
            if self.settings.cd2_configured:
                url = self.settings.cd2_url

                def changed(scope, stop):
                    def apply():
                        if stop.is_set() or not self.use_cd2 or self.settings.cd2_url != url:
                            return
                        self.settings.cd2_scope = scope
                        self.settings._cd2_authors = {
                            (r['archive']['platform'], r['archive']['uid']): r['parts'][-1]
                            for r in self.cd2_queue.rows() if r['url'] == url and r.get('scope') == scope
                            and r.get('archive') and r['archive'].get('uid') and len(r['parts']) == 4
                            and r['parts'][-1].endswith(' [UID-' + r['archive']['uid'] + ']')
                            and os.path.basename(r['parts'][-1]) == r['parts'][-1]}
                        panel = getattr(self, 'settings_panel', None)
                        if panel and hasattr(panel, 'show_cd2_scope'):
                            panel.show_cd2_scope()
                            panel.refresh_archive_layout()
                        if getattr(self, 'page', '') == 'backup':
                            self.backup.reload()
                    self.bridge.ui_call.emit(apply)
                self.cd2_queue.settings = self.settings
                self.cd2_queue.start(url, changed)
        self._cloud_sync_chip()
        self.bridge.backup_changed.emit()

    def _cloud_activate(self):
        """导入过密钥文件（gdrive\\client.json）才启用上传队列"""
        if self.cloud is not None or not gdrive.available():
            return
        try:
            self.cloud_drive = gdrive.Drive(lambda: self.settings.proxy)
            self.cloud = gdrive.Uploader(self.cloud_drive, on_change=self._cloud_sig.changed.emit)
        except Exception as e:  # noqa: BLE001 - 云盘出问题不能影响软件本身
            log.warning('谷歌云盘初始化失败: %s', e)
            self.cloud = self.cloud_drive = None

    def cloud_import_client(self, path):
        """导入密钥文件。返回错误说明，成功返回空字符串。换了密钥要重新连接账号。"""
        err = gdrive.import_client(path)
        if err:
            return err
        if self.cloud_drive is not None:
            self.cloud_drive.auth.logout()
            self.cloud_drive.auth = gdrive.Auth(self.cloud_drive.session)
        self._cloud_activate()
        self._cloud_sync_chip()
        return ''

    @property
    def cloud_ready(self):
        return bool(self.cloud and self.cloud_drive.auth.logged_in)

    def _cloud_chip(self, Chip):
        self.chip_cloud = Chip('自动上传', 'cloud_up', checkable=True)
        self.chip_cloud.toggled.connect(self._toggle_auto_upload)
        return self.chip_cloud

    def _toggle_auto_upload(self, on):
        ready = (self.settings.cd2_configured and self.cd2_queue) if self.use_cd2 else self.cloud_ready
        if on and not ready:
            self._cloud_sync_chip()
            self._open_settings('cloud')
            self.notify('请先连接当前选择的云盘，再开启自动上传')
            return
        key = 'cd2_upload' if self.use_cd2 else 'cloud_upload'
        self._toggle_setting(key, on)
        panel = getattr(self, 'settings_panel', None)
        if self.use_cd2 and panel and hasattr(panel, 'cd2_auto'):
            panel.cd2_auto.setChecked(on)
        self._cloud_sync_chip()

    def _cloud_sync_chip(self):
        if self.chip_cloud is None:
            return
        service = 'CloudDrive 2' if self.use_cd2 else 'Google Drive'
        enabled = self.settings.cd2_upload if self.use_cd2 else self.settings.cloud_upload
        chip = self.chip_cloud
        chip.blockSignals(True)
        chip.setChecked(enabled)
        chip.blockSignals(False)
        chip.setToolTip(f'新下载完成后自动上传到 {service}。已下载文件可手动备份。')
        chip.setAccessibleName(f'自动上传到 {service}')
        chip.update()
        self.bridge.backup_changed.emit()

    def cloud_account(self):
        return gdrive.account_key(self.cloud_drive.auth) if self.cloud_ready else ''

    def cloud_wanted(self):
        """现在开始的下载要不要同时上传"""
        return not self.use_cd2 and self.cloud_ready and self.settings.cloud_upload

    # ------------------------------------------------------------ 加入上传
    def _cloud_add(self, paths, folder_of, title, group, expected=0, manual=False, archive_meta=None):
        if self.use_cd2:
            from .cd2 import Problem
            if not self.cd2_queue or not self.settings.cd2_configured:
                self.notify('请先在云盘设置中保存 CD2 连接', 'error')
                return 0
            count = 0
            bundle = None
            if paths and not group.startswith('batch:'):
                bundle = (os.path.splitext(os.path.basename(paths[0]))[0], os.urandom(8).hex())
            for p in paths:
                try:
                    count += self.cd2_queue.add(p, folder_of(p), group, self.settings.cd2_url,
                                                '/', bundle, self.settings.cd2_scope, archive_meta)
                except (Problem, OSError, ValueError) as e:
                    self.notify(str(e) if isinstance(e, Problem) else '无法加入 CD2 队列', 'error')
            if count:
                self.notify(f'已加入 CD2 队列 · {count} 个文件，进度见「云盘备份」', 'ok')
            elif paths:
                self.notify('已有备份记录，可在「云盘备份」或「已清除」中查看')
            else:
                self.notify('文件已变化或不可用，请重新选择文件', 'error')
            return count
        if not self.cloud_ready:
            self.notify('请先在 设置 → 谷歌云盘 里连接谷歌账号', 'error')
            return 0
        items = [(p, folder_of(p), stamp) for p, stamp in paths if p]
        report = gdrive.UploadReport(skipped=max(0, expected - len(items)))
        n = len(self.cloud.add_many(items, title, group, self.settings.cloud_keep_local, report=report))
        if n:
            self._cloud_announced.discard(group)
            if manual:
                self.notify(f'开始上传 {n} 个文件到谷歌云盘：{title}')
        elif manual or report.skipped:
            self.notify(report.empty_message(), 'error' if report.skipped else 'info')
        return n

    def _cd2_outputs(self, outputs, primary):
        paths = [p for p, _ in outputs if p == primary or self.settings.save_cover
                 or not p.lower().endswith(('.jpg', '.jpeg', '.png', '.webp'))]
        if primary not in paths:
            return []
        paths.insert(0, paths.pop(paths.index(primary)))
        return paths

    def _with_sidecars(self, path, outputs=None):
        if not path or not os.path.isfile(path):
            return []
        return self._cd2_outputs(output_paths(outputs, str(path)), str(path))

    def _task_path(self, task):
        if task.burned_path and os.path.exists(task.burned_path):
            return task.burned_path       # 只保留弹幕版时，实际留下的是弹幕版
        return task.filepath

    def cloud_upload_task(self, task, manual=False):
        path = self._task_path(task)
        folder = gdrive.video_folder(task.video.platform, time.time())
        meta = None
        if self.use_cd2 and task.option.kind == 'video' and path:
            from . import archive, details, core
            v = task.video
            meta = archive.metadata(v.platform, v.title, v.uploader, task.tag,
                                    details.collect(v.info, task.option), v.info.get('webpage_url') or v.url)
            if getattr(task, 'archive_meta', None):
                meta = dict(task.archive_meta)
                archive.from_layout(meta, path)
            meta['burned'] = bool(task.burned_path == path)
            meta['managed'] = task.status == core.DONE and not manual
        paths = output_paths(task.outputs, path)
        if self.use_cd2:
            paths = self._cd2_outputs(paths, path)
        self._cloud_add(paths, lambda p: folder, task.video.title, task.cloud_group,
                        len(task.outputs or []) or 1, manual, archive_meta=meta)
        self._cloud_refresh_task(task.id)

    def cloud_upload_record(self, h):
        folder = gdrive.video_folder(h['platform'], h['ts'])
        title = h.get('title') or os.path.basename(h['filepath'] or '')
        from . import archive
        meta = self.history.details([h['id']]).get(h['id'], {})
        paths = output_paths(meta.get('outputs'), h['filepath'])
        if self.use_cd2:
            paths = self._cd2_outputs(paths, h["filepath"])
        self._cloud_add(paths, lambda p: folder, title, f'rec:{h["id"]}', len(meta.get('outputs') or []) or 1, True,
                        archive_meta=archive.record(h, self.history) if self.use_cd2 else None)
        self._cloud_refresh_rec(h['id'])

    # ------------------------------------------------------------ 下载记录上的进度
    def cloud_watch_record(self, rec_id, widget, show):
        """侧边栏 / 已下载的视频里的一条记录：上传时 show(短文字) 显示进度，传完 show('')。
        widget 被删掉（侧边栏刷新）后自动不再更新。"""
        if self.cloud is None:
            return
        import shiboken6
        views = [(w, f) for w, f in self._cloud_rec_views.get(rec_id, []) if shiboken6.isValid(w)]
        views.append((widget, show))
        self._cloud_rec_views[rec_id] = views
        text = self._cloud_rec_text(rec_id)
        if text:
            show(text)

    def _cloud_rec_text(self, rec_id):
        st = self.cloud.group_state(f'rec:{rec_id}') if self.cloud else None
        if not st or st[0] == gdrive.DONE:
            return ''
        state, done, total, ndone, n, err = st
        if state == gdrive.PARTIAL:
            return '部分上传'
        if state == gdrive.FAILED:
            return '失败'
        if state == gdrive.QUEUED and not done:
            return '等待'
        return f'{done * 100 // total if total else 0}%'

    def _cloud_refresh_rec(self, rec_id):
        text = self._cloud_rec_text(rec_id)
        import shiboken6
        alive = []
        for w, show in self._cloud_rec_views.get(rec_id, []):
            if shiboken6.isValid(w):        # 控件已经删掉了（侧边栏刷新过）就跳过
                show(text)
                alive.append((w, show))
        if alive:
            self._cloud_rec_views[rec_id] = alive
        else:
            self._cloud_rec_views.pop(rec_id, None)

    def cloud_upload_batch(self, b, manual=False):
        tasks = list(b.tasks(self.pan))
        paths = batch_paths(tasks)

        def folder_of(p):
            rel = os.path.relpath(os.path.dirname(p), b.save_dir) if b.save_dir else ''
            if self.use_cd2 and (os.path.isabs(rel) or '..' in rel.split(os.sep)):
                raise ValueError('invalid relative folder')
            return gdrive.pan_folder(b.provider_name, b.ts, '' if rel.startswith('..') else rel)
        if self.use_cd2:
            paths = [p for p, _ in paths]
        self._cloud_add(paths, folder_of, b.title, f'batch:{b.id}', batch_file_count(tasks), manual)
        self._cloud_refresh_batch(b.id)

    def cloud_flag_batch(self, batch_id, on=True):
        if on:
            self._cloud_flags[str(batch_id)] = self.cloud_account()
        else:
            self._cloud_flags.pop(str(batch_id), None)
        try:
            os.makedirs(gdrive.DIR, exist_ok=True)
            fsutil.write_json(_FLAGS_PATH, self._cloud_flags, unique=True)
        except OSError as exc:
            log.warning('保存待备份批次失败：%s', exc)

    def cloud_batch_finished(self, b):
        """网盘批次全部下完：开始下载时开着「云盘」开关的，现在上传"""
        if self.use_cd2:
            if self.cd2_target() and getattr(b, 'cd2_target', None) == self.cd2_target():
                self.cloud_upload_batch(b)
            return
        """只有原账号接手。保留标记直到后台队列写入成功，进程中断后可再交接。"""
        owner = self.cloud_account()
        if not owner or self._cloud_flags.get(str(b.id)) != owner or b.id in self._cloud_attempted:
            return
        self._cloud_attempted.add(b.id)
        try:
            self.cloud_upload_batch(b)
        except OSError as e:
            log.warning('未能提交云盘备份：%s', e)
            return

        self._bg(self.cloud.checkpoint, lambda saved: self._cloud_stored(b.id, owner, saved), '保存云盘队列')

    def _cloud_stored(self, batch_id, owner, saved):
        if self._cloud_flags.get(str(batch_id)) == owner:
            if saved:
                self.cloud_flag_batch(batch_id, False)
            else:
                self.notify('云盘队列未能保存，请检查剩余空间和备份进度', 'error')

    # ------------------------------------------------------------ 菜单
    def cloud_task_menu(self, m, task):
        if self.use_cd2 or self.cloud:
            paths = output_paths(task.outputs, self._task_path(task))
            self.cloud_menu(m, [p for p, _ in paths], lambda: self.cloud_upload_task(task, manual=True))

    def cloud_record_menu(self, m, h):
        if self.use_cd2 or self.cloud:
            outputs = self.history.details([h['id']]).get(h['id'], {}).get('outputs')
            paths = output_paths(outputs, h['filepath'])
            self.cloud_menu(m, [p for p, _ in paths], lambda: self.cloud_upload_record(h))

    def cloud_batch_menu(self, m, b):
        if self.use_cd2 or self.cloud:
            paths = [p for p, _ in batch_paths(b.tasks(self.pan))]
            self.cloud_menu(m, paths, lambda: self.cloud_upload_batch(b, manual=True))

    def cloud_menu(self, m, paths, upload):
        """右键菜单里加「上传到谷歌云盘」或「在谷歌云盘中查看」"""
        if self.use_cd2:
            if any(p and os.path.isfile(p) for p in paths):
                m.addAction(icons.icon('cloud_up', c('text2')), '上传到 CloudDrive 2', upload)
            return
        if self.cloud is None:
            return
        ic = icons.icon('cloud_up', c('text2'))
        done = [self.cloud.uploaded_info(p) for p in paths if p]
        done = [d for d in done if d]
        m.addSeparator()
        if done:
            fid = done[0]['id']
            m.addAction(ic, '在谷歌云盘中查看', lambda: QDesktopServices.openUrl(QUrl(gdrive.file_link(fid))))
        if len(done) < len([p for p in paths if p]):
            a = m.addAction(ic, '上传到谷歌云盘' if not done else '上传剩下的文件到谷歌云盘', upload)
            a.setEnabled(any(p and os.path.isfile(p) for p in paths))

    def cloud_status(self, group):
        """任务 / 批次上显示的一小段：云盘 45% / 已传到云盘 / 云盘上传失败"""
        if self.cloud is None:
            return '', None
        st = self.cloud.group_state(group)
        if not st:
            return '', None
        state, done, total, ndone, n, err = st
        many = f' {ndone}/{n}' if n > 1 else ''
        if state == gdrive.PARTIAL:
            return f'只上传了 {ndone}/{n} 个文件', 'err'
        if state == gdrive.DONE:
            return '已传到云盘', 'ok'
        if state == gdrive.FAILED:
            return f'云盘上传失败{many}', 'err'
        if state == gdrive.QUEUED and not done:
            return f'等待上传云盘{many}', 'text3'
        pct = done * 100 // total if total else 0
        return f'云盘 {pct}%{many}', 'info'

    def cloud_uploaded(self, path):
        return bool(self.cloud and path and self.cloud.uploaded_info(path))

    def cloud_retry(self, group):
        for j in self.cloud.group_jobs(group):
            if j['state'] == gdrive.FAILED:
                self.cloud.retry(j['id'])

    # ------------------------------------------------------------ 进度刷新
    def _cloud_on_change(self, job):
        if job.get('account') and job['account'] != self.cloud_account():
            return
        group = job.get('group', '')
        kind, _, gid = group.partition(':')
        if kind == 'task':
            self._cloud_refresh_task(int(gid.partition(":")[0]))
        elif kind == 'batch':
            self._cloud_refresh_batch(int(gid))
        elif kind == 'rec':
            self._cloud_refresh_rec(int(gid))
        st = self.cloud.group_state(group)
        if not st or st[0] in (gdrive.QUEUED, gdrive.RUNNING) or group in self._cloud_announced:
            return
        self._cloud_announced.add(group)
        state, _, _, ndone, n, err = st
        title = job.get('title') or ''
        if state == gdrive.DONE:
            self.notify(f'已上传到谷歌云盘：{title}' + (f'（{n} 个文件）' if n > 1 else ''), 'ok')
            if kind == 'rec' and getattr(self, 'page', '') == 'history':
                self._refresh_history()
        elif state == gdrive.PARTIAL:
            self.notify(f'云盘只上传了 {ndone}/{n} 个文件：{title}。{err}', 'error')
        elif state == gdrive.FAILED:
            self.notify(f'上传到谷歌云盘失败：{err}', 'error')
            log.warning('谷歌云盘上传失败 %s：%s', title, err)

    def _cloud_refresh_task(self, task_id):
        for views in (self.task_views, self.task_lines):
            v = views.get(task_id)
            if v is not None:
                try:
                    v.refresh()
                except RuntimeError:
                    pass

    def _cloud_refresh_batch(self, batch_id):
        v = self.pan_views.get(batch_id) if hasattr(self, 'pan_views') else None
        if v is not None:
            try:
                v.refresh()
            except RuntimeError:
                pass

    # ------------------------------------------------------------ 账号
    def cloud_login(self, on_done):
        """后台打开浏览器授权；完成后 on_done(邮箱, 错误) 在界面线程里调用"""
        def finish(email, err):
            try:
                self._cloud_sig.login_done.disconnect()
            except (RuntimeError, TypeError):
                pass
            if not err:
                self._cloud_sync_chip()
                self._pan_check_batches()
                self.cloud.wake()
            on_done(email, err)
        self._cloud_sig.login_done.connect(finish)

        def work():
            try:
                self.cloud_drive.auth.login()
                user = self.cloud_drive.account().get('user') or {}
                email = user.get('emailAddress')
                if not email:
                    self.cloud_drive.auth.logout()
                    raise gdrive.AuthError('没有取得谷歌账号邮箱，请重新连接')
                self.cloud_drive.auth.set_email(email)
                self._cloud_sig.login_done.emit(email, '')
            except Exception as e:  # noqa: BLE001
                self._cloud_sig.login_done.emit('', str(e) or type(e).__name__)
        threading.Thread(target=work, daemon=True).start()

    def cloud_logout(self):
        self.cloud_drive.auth.logout()
        self.cloud.wake()
        self._cloud_sync_chip()

    def cloud_open_root(self):
        QDesktopServices.openUrl(QUrl(self.cloud_drive.folder_link([gdrive.ROOT_NAME])))


def task_cloud_text(win, task):
    """TaskView 里用：这个任务的云盘状态文字和颜色"""
    if getattr(win, 'cloud', None) is None:
        return '', None
    text, role = win.cloud_status(task.cloud_group)
    if not text and getattr(task, 'cloud', False) and task.status not in (core.DONE, core.EXISTS,
                                                                           core.FAILED, core.CANCELED):
        return '下完后上传云盘', 'text3'
    return text, role
