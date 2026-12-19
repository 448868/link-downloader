"""CD2 backup inventory and per-file queue controls for the Windows client."""
import os
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QPlainTextEdit, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from . import archive, cd2, gdrive, ui
from .history import VIDEO
from .theme import c

MISSING, ABSENT = '未备份', '本地不可用'
FILTERS = [('all', '全部'), ('missing', MISSING), ('active', '进行中'), ('pending', '待确认'),
           ('failed', cd2.FAIL), ('done', '已备份'), ('verified', cd2.DONE), ('visible', cd2.VISIBLE), ('confirmed', cd2.CONFIRMED), ('instant', '秒传'), ('reused', '云端复用'), ('deleted', '本地已删除'), ('superseded', '已替换'), ('trash', '旧版已回收'), ('absent', ABSENT), ('hidden', '已清除')]
GROUPS = {'已替换': 'superseded', cd2.WAIT: 'active', cd2.SENDING: 'active', cd2.CHECK: 'pending', cd2.FAIL: 'failed',
          cd2.DONE: 'done', cd2.VISIBLE: 'done', cd2.CONFIRMED: 'done', MISSING: 'missing', ABSENT: 'absent'}


def can_arrange(row):
    return (row['state'] == cd2.DONE and row.get('reused') and not row.get('superseded')
            and row.get('planned') and row['dest'] != row['planned'])


def group(row):
    if row['state'] == cd2.CHECK and row.get('remote_status') in cd2.LIVE_STAGES:
        return 'active'
    return GROUPS[row['state']]


def at_target(job, url, root, scope):
    if job['url'] != url:
        return False
    return (cd2.target_root(job['root'], job.get('scope', '')) == cd2.target_root(root, scope)
            or (not job.get('scope') and job['root'] == root))


def inventory(records, jobs, url, root, scope=''):
    """Only explicit download records, never directory contents or unrelated local files."""
    known = {(j['path'].casefold(), tuple(j['identity'])) for j in jobs
             if at_target(j, url, root, scope)}
    recycled = {j['path'].casefold() for j in jobs if (j.get('trashed') or j.get('deleted')) and at_target(j, url, root, scope)}
    seen, rows = set(), []
    for h in records:
        if not h.get('filepath'):
            continue
        path = Path(h['filepath']).absolute()
        key = str(path).casefold()
        if key in seen:
            continue
        seen.add(key)
        try:
            ident = cd2.identity(path)
            if (key, tuple(ident)) in known:
                continue
            state, note = MISSING, '当前目标下没有此版本的备份记录'
        except (OSError, cd2.Problem, ValueError):
            if key in recycled and not path.exists():
                continue
            ident = [0, 0, h.get('size') or 0, 0]
            state, note = ABSENT, '文件已移动、不可读或不是单个已完成文件'
        rows.append(dict(id=f"local:{h['id']}", record=h, path=str(path), identity=ident,
                         state=state, note=note, updated=h.get('ts', 0)))
    return rows


def size(n):
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f'{n:.0f} B' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024


def timestamp(value):
    return time.strftime('%m-%d %H:%M', time.localtime(value)) if value else '—'


def destination(row):
    return row.get('scope', '').rstrip('/') + row.get('dest', '')


def phase(row):
    n = row['identity'][2]

    def amount(done):
        pct = done * 1000 // max(1, n) / 10
        return f'{pct:.1f}%   {size(done)} / {size(n)}'

    if row['state'] == cd2.SENDING:
        if not row.get('started'):
            return row['note']
        return "本机 → CD2   " + amount(row.get('sent', 0))
    if row['state'] == cd2.CHECK and row.get('remote_status') == '云端传输中':
        return 'CD2 → 云端   ' + amount(row['remote_bytes'])
    return row['note'] or destination(row)


class BackupPage(QWidget):
    def __init__(self, win):
        from .gui import button, centered, label
        super().__init__()
        self.win = win
        self.adding = False
        self.records, self.shown = [], {}
        self.generation = 0
        self.missing = []
        self.signature = None
        self.summary = label('', 'meta')
        self.summary.setTextFormat(Qt.PlainText)
        self.pause = button('暂停队列', self.toggle_pause)
        head = win._page_header('云盘备份', [
            button('选择文件', self.pick, icon='folder'),
            self.pause, button('备份设置', lambda: win._open_settings('cloud'), icon='settings')
        ], self.summary)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 20)
        layout.setSpacing(0)
        layout.addWidget(centered(head, 1080, (32, 0, 32, 0)))
        body = QWidget()
        layout.addWidget(centered(body, 1080, (32, 0, 32, 0)), 1)
        col = QVBoxLayout(body)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(12)
        search = QHBoxLayout()
        self.find = QLineEdit()
        self.find.setPlaceholderText('搜索文件名、保存路径或失败原因')
        self.find.setClearButtonEnabled(True)
        self.filter = ui.Combo()
        for key, text in FILTERS:
            self.filter.addItem(text, key)
        self.filter.setMinimumWidth(142)
        search.addWidget(self.filter)
        search.addWidget(self.find, 1)
        search.addWidget(button('刷新', self.reload, icon='refresh'))
        self.clear_history = button('清除记录', self.change_history)
        search.addWidget(self.clear_history)
        col.addLayout(search)
        self.stats = QHBoxLayout()
        self.tabs = {}
        for key, title in FILTERS[1:6]:
            chip = ui.Chip(title, checkable=True, height=30)
            chip.clicked.connect(lambda _=False, k=key: self.toggle_filter(k))
            self.stats.addWidget(chip)
            self.tabs[key] = chip
        self.stats.addStretch(1)
        col.addLayout(self.stats)
        self.table = QTreeWidget()
        self.table.setHeaderLabels(['文件', '状态', '大小', '进度与说明', '更新时间'])
        self.table.setRootIsDecorated(False)
        self.table.setUniformRowHeights(True)
        self.table.setSelectionMode(QTreeWidget.ExtendedSelection)
        self.table.setSelectionBehavior(QTreeWidget.SelectRows)
        self.table.setTextElideMode(Qt.ElideMiddle)
        self.table.setAlternatingRowColors(False)
        self.table.setStyleSheet('QTreeWidget::item {height: 38px;} QHeaderView::section {padding: 7px;}')
        header = self.table.header()
        header.setStretchLastSection(False)
        for i, width in enumerate((0, 112, 86, 0, 106)):
            if width:
                self.table.setColumnWidth(i, width)
            else:
                header.setSectionResizeMode(i, QHeaderView.Stretch)
        col.addWidget(self.table, 1)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setMaximumHeight(112)
        self.detail.setMinimumHeight(80)
        col.addWidget(self.detail)
        actions = QHBoxLayout()
        self.back = button('备份所选', self.enqueue, 'primary', icon='cloud_up')
        self.retry = button('重试 / 核对', self.retry_selected)
        self.all_missing = button('备份全部未备份', self.enqueue_all)
        actions.addWidget(self.back)
        actions.addWidget(self.retry)
        self.confirm = button('我已在网盘核对', self.confirm_selected)
        self.confirm.hide()
        actions.addWidget(self.confirm)
        actions.addStretch()
        actions.addWidget(self.all_missing)
        col.addLayout(actions)
        self.table.itemSelectionChanged.connect(self.details)
        self.find.textChanged.connect(self.refresh)
        self.filter.currentIndexChanged.connect(self.refresh)
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self.tick)
        self.events = QTimer(self, singleShot=True, interval=60)
        self.events.timeout.connect(self.tick)
        win.bridge.backup_changed.connect(self.schedule)
        self.schedule()

    def schedule(self):
        if not self.events.isActive():
            self.events.start()

    def open_filter(self, key):
        self.find.clear()
        self.filter.setCurrentIndex(self.filter.findData(key))
        self.win._go('backup')

    def toggle_filter(self, key):
        self.filter.setCurrentIndex(0 if self.filter.currentData() == key else self.filter.findData(key))

    def rows(self):
        q = self.win.cd2_queue
        return q.rows() if q else []

    def tick(self):
        rows = [j for j in self.rows() if not j.get('history_hidden')]
        active = self.win.use_cd2 and not self.paused() and any(
            j['url'] == self.win.settings.cd2_url and group(j) == 'active' for j in rows)
        if active and not self.timer.isActive():
            self.timer.start()
        elif not active:
            self.timer.stop()
        for key, item in self.win.backup_shortcuts.items():
            count = sum(group(j) == key for j in rows)
            item.set_trailing(str(count))
        if self.isVisible():
            sig = [(j['id'], j['state'], j.get('remote_status'), j.get('note')) for j in rows]
            sig.append((self.ready(), self.paused(), self.win.settings.cd2_upload))
            if self.signature != sig:
                self.signature = sig
                self.refresh()
            else:
                self.update_progress(rows)

    def update_progress(self, rows):
        by_id = {j['id']: j for j in rows}
        changed = False
        for index in range(self.table.topLevelItemCount()):
            item = self.table.topLevelItem(index)
            key = item.data(0, Qt.UserRole)
            job = by_id.get(key)
            if not job or job == self.shown.get(key):
                continue
            self.shown[key] = job
            item.setText(3, phase(job))
            item.setToolTip(3, phase(job))
            item.setText(4, timestamp(job.get('updated')))
            changed |= item.isSelected()
        if changed:
            self.details()

    def ready(self):
        return bool(not self.adding and self.win.use_cd2 and self.win.cd2_queue and self.win.settings.cd2_configured)

    def paused(self):
        return bool(self.win.cd2_queue and self.win.cd2_queue.stop.is_set())

    def reload(self):
        if self.win.cd2_queue:
            self.win.cd2_queue.wake.set()
            self.win.cd2_queue.refresh_checks()
        self.generation += 1
        gen = self.generation
        w = self.win
        url, root, scope = w.settings.cd2_url, '/', w.settings.cd2_scope
        jobs = self.rows()

        def load():
            recs = w.history.recent(limit=-1, kind=VIDEO) if w.history else []
            return inventory(recs, jobs, url, root, scope)

        def loaded(records):
            if gen == self.generation:
                self.records = records
                self.refresh()

        self.refresh()
        w._bg(load, loaded, '读取备份清单')

    def refresh(self):
        w, s = self.win, self.win.settings
        ready = self.ready()
        self.pause.setEnabled(ready)
        self.pause.setText('继续队列' if self.paused() else '暂停队列')
        target = s.cd2_scope or '暂时无法读取令牌根目录，请测试连接'
        self.summary.setText(f"CloudDrive 2   ·   自动上传{'已开' if s.cd2_upload else '已关'}   ·   "
                             f"{'已暂停' if self.paused() else '目标'}   {target}" if ready else
                             '请先在备份设置中选择 CloudDrive 2 并保存连接')
        if self.adding:
            self.summary.setText('正在核对文件并批量加入备份队列…')
        rows = self.rows()[::-1]
        known = {(j['path'].casefold(), tuple(j['identity'])) for j in rows
                 if at_target(j, s.cd2_url, '/', s.cd2_scope)}
        rows += [r for r in self.records if (r['path'].casefold(), tuple(r['identity'])) not in known]
        self.missing = [r for r in rows if r['state'] == MISSING]
        self.all_missing.setEnabled(ready and bool(self.missing))
        key, query = self.filter.currentData(), self.find.text().strip().casefold()
        history_view = key == 'hidden'
        visible = [j for j in rows if not j.get('history_hidden')]
        rows = [j for j in rows if j.get('history_hidden')] if history_view else visible
        for k, title in FILTERS:
            if k in self.tabs:
                count = sum(group(j) == k for j in visible)
                self.tabs[k].setText(f'{title} {count}')
                self.tabs[k].setChecked(k == key)
        selected = {j['id'] for j in self.selected()}
        scroll = self.table.verticalScrollBar()
        pos = scroll.value()
        self.table.blockSignals(True)
        self.table.setUpdatesEnabled(False)
        self.table.clear()
        self.shown = {}
        for j in rows:
            flag = {'instant': 'instant', 'reused': 'reused', 'trash': 'trashed', 'deleted': 'deleted'}.get(key)
            if key not in ('all', 'hidden', group(j)) and not (flag and j.get(flag)) and not (
                    j['state'] == {'verified': cd2.DONE, 'visible': cd2.VISIBLE, 'confirmed': cd2.CONFIRMED}.get(key)):
                continue
            if query and query not in (j['path'] + destination(j) + j['note'] + j.get('cleanup', '')).casefold():
                continue
            self.shown[j['id']] = j
            state = j.get('remote_status') if j['state'] == cd2.CHECK and group(j) == 'active' else j['state']
            item = QTreeWidgetItem(self.table, [os.path.basename(j['path']), state, size(j['identity'][2]),
                                                phase(j), timestamp(j.get('updated'))])
            item.setData(0, Qt.UserRole, j['id'])
            item.setToolTip(0, j['path'])
            item.setToolTip(3, phase(j))
            item.setForeground(1, c({cd2.FAIL: 'err', cd2.DONE: 'ok', cd2.SENDING: 'accent'}.get(state, 'text2')))
            if j['id'] in selected:
                item.setSelected(True)
        self.table.setUpdatesEnabled(True)
        self.table.blockSignals(False)
        scroll.setValue(pos)
        self.details()

    def selected(self):
        return [self.shown[i.data(0, Qt.UserRole)] for i in self.table.selectedItems()]

    def change_history(self):
        selected = self.selected()
        rows = [j for j in (selected or self.shown.values()) if j['state'] in cd2.HISTORY_STATES]
        if not rows or not self.win.cd2_queue:
            return
        hidden = self.filter.currentData() != 'hidden'
        verb = '清除' if hidden else '恢复'
        scope = '所选' if selected else '当前列表'
        message = '仅处理已结束的备份记录。保留本地文件、云端文件、下载历史和查重信息。'
        if hidden:
            message += '可在筛选菜单的「已清除」中恢复。'
        if not ui.confirm(self, f'{verb}{scope}的 {len(rows)} 条记录？', message, ok=verb):
            return
        try:
            n = self.win.cd2_queue.set_history_hidden(rows, hidden)
        except OSError:
            self.win.notify('无法保存备份记录，请检查本地可用空间', 'error')
            return
        self.win.notify(f'已{verb} {n} 条备份记录')
        self.refresh()

    def details(self):
        rows = self.selected()
        restore = self.filter.currentData() == 'hidden'
        self.clear_history.setText(('恢复' if restore else '清除') + ('所选' if rows else '记录'))
        self.clear_history.setEnabled(any(j['state'] in cd2.HISTORY_STATES for j in (rows or self.shown.values())))
        self.back.setEnabled(self.ready() and any(j['state'] == MISSING for j in rows))
        retry = [j for j in rows if j['state'] in (cd2.FAIL, cd2.CHECK, cd2.VISIBLE)]
        arrange = rows and all(can_arrange(j) for j in rows)
        self.retry.setEnabled(self.ready() and bool(retry or arrange))
        self.retry.setText('移至规范位置' if arrange else '重新核对' if retry and all(j['started'] for j in retry) else '重试 / 核对')
        self.confirm.setVisible(len(rows) == 1 and rows[0]['state'] in (cd2.CHECK, cd2.VISIBLE)
                                and not rows[0].get('replace_old') and not rows[0].get('remote_status') and bool(rows[0].get('sha1')))
        if len(rows) == 1:
            j = rows[0]
            text = f"本地   {j['path']}\n目标   {destination(j) or '按令牌根目录和分类生成'}\n{phase(j)}"
            if 'record' not in j:
                text += '\n传输方式   ' + ('云端复用 · 未上传' if j.get('reused') else
                                       'CD2 报告秒传成功' if j.get('instant') else '已验证后覆盖' if j.get('replaced') else '未确认秒传')
                if j.get('planned') and j['planned'] != j['dest']:
                    text += '\n归档目标   ' + j.get('scope', '').rstrip('/') + j['planned']
                if j.get('cleanup'):
                    text += '\n本地   ' + j['cleanup']
                if j['started'] and j.get('scope') and j['scope'] != self.win.settings.cd2_scope:
                    text += '   ·   历史位置，令牌已切换，不会重复上传'
        elif rows:
            text = f'选中 {len(rows)} 项。备份仅处理未备份文件，已发起写入的任务仅重新核对。'
        elif not self.shown:
            text = '没有匹配的文件。秒传只统计 CD2 明确报告成功的任务。' if self.filter.currentData() == 'instant' else '暂无匹配记录。可以选择本地文件，或刷新下载记录。'
        else:
            text = '选择文件查看详情，按 Ctrl 或 Shift 多选。未备份依据已下载视频和当前目标的本地记录判断，不扫描网盘。'
        if self.detail.toPlainText() != text:
            self.detail.setPlainText(text)

    def toggle_pause(self):
        if not self.ready():
            return
        if self.paused():
            self.win.sync_cd2()
        else:
            self.win.cd2_queue.close()
        self.tick()

    def pick(self):
        if self.adding:
            return
        if not self.ready():
            self.win._open_settings('cloud')
            return
        paths, _ = QFileDialog.getOpenFileNames(self, '选择要备份的文件')
        if paths:
            self.win._cloud_add(paths, lambda _: ['链接解析下载器', '手动备份'], '', 'batch:manual')
            self.open_filter('all')

    def enqueue_all(self):
        if self.missing and ui.confirm(self, f'备份 {len(self.missing)} 个未备份视频？',
                                       '将添加全部未备份视频及对应字幕、封面，包括当前筛选外的文件。', ok='加入队列'):
            self.enqueue(self.missing)

    def enqueue(self, rows=None):
        if not self.ready():
            return
        records = rows if isinstance(rows, list) else self.selected()
        todo = [j for j in records if j['state'] == MISSING]
        if not todo:
            return
        w, s = self.win, self.win.settings
        queue, url, root, scope = w.cd2_queue, s.cd2_url, '/', s.cd2_scope
        self.adding = True
        self.refresh()

        def add_records():
            added = failed = 0
            for j in todo:
                h, path = j['record'], Path(j['path'])
                try:
                    if cd2.identity(path) != j['identity']:
                        raise cd2.Problem('文件已变化')
                    folder = gdrive.video_folder(h['platform'], h['ts'])
                    meta = archive.record(h, w.history)
                    bundle = path.stem, os.urandom(8).hex()
                    outputs = w.history.details([h['id']]).get(h['id'], {}).get('outputs')
                    files = w._with_sidecars(str(path), outputs)
                    if str(path) not in files:
                        raise cd2.Problem('主文件与下载清单不一致')
                    for file in files:
                        added += queue.add(file, folder, f"rec:{h['id']}", url, root, bundle, scope, meta)
                except (cd2.Problem, OSError, ValueError):
                    failed += 1
            return added, failed

        def finished(result):
            self.adding = False
            added, failed = result
            w.notify(f'新增 {added} 个文件，{failed} 组未能完整加入', 'error' if failed else 'ok')
            self.filter.setCurrentIndex(0)
            self.reload()

        w._bg(add_records, finished, '批量加入备份')

    def confirm_selected(self):
        rows = self.selected()
        if len(rows) != 1:
            return
        job = rows[0]
        if ui.confirm(self, '已在网盘打开并核对这个文件？',
                      destination(job) + '\n仅记录你的确认，停止自动核对，不删除本地文件。', ok='我已核对'):
            try:
                self.win.cd2_queue.confirm(job['id'])
            except (cd2.Problem, OSError):
                self.win.notify('无法保存确认，请刷新任务', 'error')
            self.refresh()

    def retry_selected(self):
        if not self.ready():
            return
        w, s = self.win, self.win.settings
        selected = self.selected()
        jobs = selected if all(can_arrange(j) for j in selected) else [
            j for j in selected if j['state'] in (cd2.FAIL, cd2.CHECK, cd2.VISIBLE)]
        if any(j['url'] != s.cd2_url or (j['started'] and j.get('scope') and
                                        j['scope'] != s.cd2_scope) for j in jobs):
            w.notify('已写入记录只核对原位置，请在 CD2 恢复原令牌根目录', 'error')
            return
        try:
            for j in jobs:
                if can_arrange(j):
                    w.cd2_queue.arrange(j['id'])
                elif not j['started']:
                    w.cd2_queue.retarget(j['id'], s.cd2_url, '/', s.cd2_scope)
                else:
                    w.cd2_queue.retry(j['id'])
        except (cd2.Problem, OSError) as exc:
            w.notify(str(exc) if isinstance(exc, cd2.Problem) else '保存任务失败', 'error')
        self.open_filter('all')
