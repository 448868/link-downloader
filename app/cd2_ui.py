"""CD2 settings and persistent per-file transfer list."""
import threading

import shiboken6
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QPushButton, QVBoxLayout

from . import cd2, icons
from .theme import c


def add_controls(panel, host):
    win, settings = panel.win, panel.s
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    panel._section(layout, '连接 CloudDrive 2', first=True)
    address = QLineEdit(settings.cd2_url)
    secret = QLineEdit()
    secret.setEchoMode(QLineEdit.Password)
    secret.setPlaceholderText('请输入访问令牌')
    reveal = secret.addAction(icons.icon('eye', c('text2'), 18), QLineEdit.TrailingPosition)
    reveal.setCheckable(True)

    def toggle_eye(visible):
        secret.setEchoMode(QLineEdit.Normal if visible else QLineEdit.Password)
        reveal.setIcon(icons.icon('eye_off' if visible else 'eye', c('text2'), 18))
        reveal.setToolTip('隐藏令牌' if visible else '显示令牌')
        secret.setCursorPosition(0)

    reveal.toggled.connect(toggle_eye)
    toggle_eye(False)

    def load_saved(url):
        reveal.setChecked(False)
        try:
            saved = cd2.token_for(url.strip()) if url.strip() == settings.cd2_url else ''
        except cd2.Problem:
            saved = ''
        secret.setText(saved)

    panel.closed.connect(lambda: reveal.setChecked(False))
    if hasattr(panel, 'stack') and hasattr(panel.stack, 'currentChanged'):
        panel.stack.currentChanged.connect(lambda _: reveal.setChecked(False))
    address.textChanged.connect(load_saved)
    load_saved(address.text())
    for title, widget in [('服务地址', address), ('访问令牌', secret)]:
        widget.setFixedWidth(280)
        panel._row(layout, title, '', widget, tip=False)
    target = panel._row(layout, '令牌根目录', '读取中', tip=False)
    target.setTextFormat(Qt.PlainText)
    buttons = QHBoxLayout()
    layout.addLayout(buttons)
    status = panel._row(layout, '连接状态', '在 CD2 令牌管理中更改根目录，备份时自动分类。', tip=False)
    status.setTextFormat(Qt.PlainText)
    active = [None]
    edited = [False]

    def show_scope():
        if not edited[0] and not active[0]:
            target.set_status(settings.cd2_scope or ('暂未读取，请测试连接' if settings.cd2_configured else '保存连接后自动读取'))

    def cancel():
        req, active[0] = active[0], None
        if req:
            if req[0]:
                req[0].channel.close()
            status.set_status('已取消')

    def connect(saving=False):
        cancel()
        url, entered = address.text().strip(), secret.text().strip()
        if not entered:
            status.set_status('请输入访问令牌', error=True)
            return
        req = [None, saving]
        active[0] = req
        status.set_status('正在读取令牌根目录…')

        def finish(scope, message, error):
            if not shiboken6.isValid(host) or active[0] is not req:
                return
            active[0] = None
            if not error and saving:
                previous = settings.cd2_url, settings.cd2_scope, settings.cd2_configured
                try:
                    cd2.save_token(url, entered)
                    settings.cd2_url, settings.cd2_scope, settings.cd2_configured = url, scope, True
                    if win._save_settings() is False:
                        raise OSError
                except (OSError, cd2.Problem):
                    settings.cd2_url, settings.cd2_scope, settings.cd2_configured = previous
                    message, error = '连接保存失败，请检查本地设置目录', True
                    if win.cd2_queue:
                        win.cd2_queue.close()
                else:
                    reveal.setChecked(False)
                    edited[0] = False
                    win.sync_cd2()
                    if getattr(win, 'page', '') == 'backup':
                        win.backup.reload()
                    message = '连接已保存 · ' + message
            elif not error and not edited[0] and settings.cd2_configured:
                settings.cd2_scope = scope
                if win.cd2_queue:
                    win.cd2_queue.wake.set()
            elif not error:
                message += ' · 点击「保存连接」应用此令牌'
            target.set_status(scope or '读取失败')
            status.set_status(message, error=error)
            if saving and not host.isVisible():
                win.notify(message, 'error' if error else 'ok')

        def work():
            try:
                client = req[0] = cd2.Client(url, entered)
                if active[0] is not req:
                    return
                scope = client.scoped_root()
                client.files('/')
                result = scope, '目录可读 · ' + client.permission_note(), False
            except Exception as exc:
                result = '', str(exc) if isinstance(exc, cd2.Problem) else '连接失败，请检查地址和令牌', True
            finally:
                if req[0]:
                    req[0].channel.close()
            win.bridge.ui_call.emit(lambda: finish(*result))
        threading.Thread(target=work, daemon=True).start()

    def reset():
        if active[0] and active[0][1]:
            return
        cancel()
        address.setText(settings.cd2_url)
        load_saved(settings.cd2_url)
        edited[0] = False
        show_scope()
        status.set_status('在 CD2 令牌管理中更改根目录，备份时自动分类。')

    def invalidate():
        cancel()
        edited[0] = True
        target.set_status('测试连接后显示')
        status.set_status('连接已修改，请测试或保存')

    panel.reset_cd2 = reset
    panel.show_cd2_scope = show_scope
    panel.closed.connect(lambda: cancel() if active[0] and not active[0][1] else None)
    for field in (address, secret):
        field.textEdited.connect(invalidate)
    for title, callback in [('测试连接', lambda: connect()), ('取消请求', cancel), ('保存连接', lambda: connect(True))]:
        button = QPushButton(title)
        button.clicked.connect(callback)
        if title == '保存连接':
            button.setObjectName('primary')
        buttons.addWidget(button)
    show_scope()

    panel._section(layout, '上传')
    panel.cd2_auto = panel._toggle('cd2_upload')
    panel._row(layout, '自动上传', '与首页开关同步，下载完成后按平台和作者自动归档，未识别 UID 的视频单独存放。', panel.cd2_auto)
    panel._row(layout, '超出上限永久删除', '默认关闭。开启即生效，按下载时间从最早的已验证视频开始永久删除本地原件，不经过回收站。', panel._toggle('cd2_delete_over_limit'), tip=False)
    limit = panel._spin('cd2_limit_gib', 1, 65536)
    limit.setSuffix(' GiB')
    limit.setFixedWidth(140)
    limit.setKeyboardTracking(False)
    panel._row(layout, '本地视频上限', '按当前下载目录和令牌范围统计。保留未验证文件及附件。不处理手动导入的文件。', limit, tip=False)
    panel._row(layout, '同步视频元数据', '在令牌工作区的「链接解析下载器/元数据」保存本机 JSON 清单。变更合并写入，每小时核对云端。', panel._toggle('cd2_sync_metadata'), tip=False)
    publish = QPushButton('立即同步')
    publish_row = panel._row(layout, '云端 JSON 目录', '', publish, tip=False)
    publish_row.setTextFormat(Qt.PlainText)
    pull = QPushButton('读取云端清单')
    status_row = panel._row(layout, '清单状态', '等待连接', pull, tip=False)

    def show_sync():
        q = win.cd2_queue
        pull.setEnabled(bool(q and settings.cd2_sync_metadata and settings.cd2_scope and not q.stop.is_set()))
        publish.setEnabled(pull.isEnabled() and not q.force_manifest.is_set() and not q.manifest_busy)
        folder = (settings.cd2_scope or '令牌根目录').rstrip('/') + '/链接解析下载器/元数据/'
        publish_row.set_status(folder)
        status_row.set_status(q.manifest_status if q and settings.cd2_sync_metadata else '仅保存本地清单 · 开启同步后才会创建云端目录')

    def publish_now():
        q = win.cd2_queue
        if q and settings.cd2_sync_metadata:
            q.manifest_status = '等待当前任务完成后核对并上传清单'
            q.force_manifest.set()
            q.wake.set()
            show_sync()

    publish.clicked.connect(publish_now)

    def request_pull():
        if win.cd2_queue:
            win.cd2_queue.pull_requested = True
            win.cd2_queue.manifest_status = '等当前上传完成后读取'
            win.cd2_queue.wake.set()
            show_sync()

    pull.clicked.connect(request_pull)
    sync_timer = QTimer(host)
    sync_timer.timeout.connect(show_sync)
    sync_timer.start(2000)
    show_sync()
    scan = QPushButton('更新视频索引')

    def rebuild():
        queue, scope, url = win.cd2_queue, settings.cd2_scope, settings.cd2_url
        if not queue or not scope or queue.stop.is_set():
            win.notify('请先连接 CD2 并启动备份队列')
            return
        scan.setEnabled(False)
        scan.setText('正在索引…')

        def finish(message):
            if shiboken6.isValid(scan):
                scan.setEnabled(True)
                scan.setText('更新视频索引')
            win.notify(message)
        def work():
            message = queue.rebuild_index(url, scope)
            if shiboken6.isValid(win.bridge):
                win.bridge.ui_call.emit(lambda: finish(message))
        threading.Thread(target=work, daemon=True).start()

    scan.clicked.connect(rebuild)
    panel._row(layout, '查找已有备份', '只读扫描令牌根目录下的「链接解析下载器/视频分区」。已有备份记录会自动参与查重。暂停队列可停止扫描。', scan, tip=False)
    manage = QPushButton('打开云盘备份')
    manage.clicked.connect(lambda: win._go('backup'))
    panel._row(layout, '备份记录', '查看进度、未备份文件和失败原因，或重试未写入任务。', manage, tip=False)
