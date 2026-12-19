"""历史页和侧边栏的下载记录与解析记录。"""
import os
from PySide6.QtCore import QPoint, QRectF, Qt
from PySide6.QtGui import QGuiApplication, QPainter
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QVBoxLayout, QWidget
from . import core
from .history import PAN
from .theme import c
from .ui import IconButton, PlatformTag
from .widgets import ElidedLabel, HistoryCover
from .fmt import fmt_ago
from .ui_kit import reveal_in_explorer, clear_widget


class HistoryRow(QWidget):
    """历史记录里的一行：平台、标题、清晰度 · 大小 · 时间；悬停时出现操作按钮。"""

    def __init__(self, win, h):
        super().__init__()
        self.win, self.h = win, h
        self.setAttribute(Qt.WA_Hover)
        self.setFixedHeight(80)
        # 文件还在不在：历史页是后台线程查好放在 h['exists'] 里的（下载目录在机械盘 / 移动硬盘 / 网络位置时查起来慢）
        exists = h['exists'] if 'exists' in h else (bool(h['filepath']) and os.path.exists(h['filepath']))
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 10, 8)
        lay.setSpacing(12)
        lay.addWidget(HistoryCover(win.thumbs, h['vkey'], h['filepath'] if exists else ''))
        col = QVBoxLayout()
        col.setSpacing(2)
        title = ElidedLabel(h['title'] or h['url'], 'rowLabel')
        title.set_full_text(h['title'] or h['url'], f'{h["title"]}\n{h["filepath"]}' +
                            ('' if exists else '\n（文件已被移动或删除）'))
        if not exists:
            title.setStyleSheet(f'color: {c("text3").name()};')
        in_cloud = win.cloud_uploaded(h['filepath'])
        bits = [(h['quality'] or '').replace('] [', ' · '), core.fmt_size(h['size']) if h['size'] else '',
                fmt_ago(h['ts'])] + ([] if exists else ['文件已不在原位置' if not in_cloud else '本地已删除'])
        if in_cloud:
            bits.append('已传到云盘')
        col.addWidget(title)
        meta = ElidedLabel('  ·  '.join(b for b in bits if b), 'meta')
        info = QHBoxLayout()
        info.addWidget(PlatformTag(h['platform']))
        info.addWidget(meta, 1)
        col.addLayout(info)
        win.cloud_watch_record(h['id'], meta, lambda t, base=[b for b in bits if b and b != '已传到云盘']: meta.set_full_text(
            '  ·  '.join(base + ([f'云盘 {t}' if t[0].isdigit() else f'云盘{"上传失败" if t == "失败" else "等待上传"}']
                                 if t else ['已传到云盘'] if win.cloud_uploaded(h['filepath']) else []))))
        lay.addLayout(col, 1)
        self.ops = clear_widget()
        oh = QHBoxLayout(self.ops)
        oh.setContentsMargins(0, 0, 0, 0)
        oh.setSpacing(2)
        for icon, tip, slot, ok in (
                ('play_circle', '打开', lambda: os.startfile(h['filepath']), exists),
                ('folder', '打开所在文件夹', lambda: reveal_in_explorer(h['filepath']), exists),
                ('refresh', '重新解析', lambda: win._reparse_url(h['url']), True),
                ('trash', '删除这条记录（不删文件）', lambda: win._delete_history(h['id']), True),
                ('more', '详细信息、重命名、移至分区…', None, True)):
            b = IconButton(icon, tip, size=30, icon_size=17)
            if slot:
                b.clicked.connect(slot)
            else:
                b.clicked.connect(lambda _=False, bb=b: win._item_menu(h, bb.mapToGlobal(QPoint(0, bb.height() + 4))))
            b.setEnabled(ok)
            oh.addWidget(b)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(lambda pos: win._item_menu(h, self.mapToGlobal(pos)))
        self.ops.setVisible(False)
        lay.addWidget(self.ops)
        self.exists = exists

    def enterEvent(self, e):
        self.ops.setVisible(True)
        super().enterEvent(e)

    def leaveEvent(self, e):
        self.ops.setVisible(False)
        super().leaveEvent(e)

    def mouseDoubleClickEvent(self, e):
        if self.exists:
            os.startfile(self.h['filepath'])

    def paintEvent(self, e):
        if self.underMouse():
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(c('hover'))
            p.drawRoundedRect(QRectF(self.rect()), 10, 10)


class ParseRow(QWidget):
    """历史记录（解析记录）里的一行：平台、标题、信息 · 时间。点一下重新解析，悬停时出现操作按钮。"""

    def __init__(self, win, rec):
        super().__init__()
        self.win, self.rec = win, rec
        self.setAttribute(Qt.WA_Hover)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(62 if rec['kind'] == PAN else 80)
        pan_rec = rec['kind'] == PAN
        self.pick = QCheckBox()
        self.pick.setAccessibleName('选择解析记录 ' + (rec['title'] or rec['url']))
        self.pick.hide()
        lay = QHBoxLayout(self)
        lay.addWidget(self.pick)
        lay.setContentsMargins(12, 8, 10, 8)
        lay.setSpacing(12)
        if pan_rec:
            lay.addWidget(PlatformTag(rec['platform']))
        else:
            lay.addWidget(HistoryCover(win.thumbs, rec['pkey']))
        col = QVBoxLayout()
        col.setSpacing(2)
        title = ElidedLabel(rec['title'] or rec['url'], 'rowLabel')
        title.set_full_text(rec['title'] or rec['url'], f'{rec["title"]}\n{rec["url"]}\n点击重新解析')
        sec = win.sections.get(rec['section_id']) if rec.get('section_id') else None
        bits = ['网盘分享' if pan_rec else '视频', rec['info'] or '', f'「{sec["name"]}」分区' if sec and not sec['builtin'] else '',
                fmt_ago(rec['ts'])]
        col.addWidget(title)
        info = QHBoxLayout()
        if not pan_rec:
            info.addWidget(PlatformTag(rec['platform']))
        info.addWidget(ElidedLabel('  ·  '.join(b for b in bits if b), 'meta'), 1)
        col.addLayout(info)
        lay.addLayout(col, 1)
        self.ops = clear_widget()
        oh = QHBoxLayout(self.ops)
        oh.setContentsMargins(0, 0, 0, 0)
        oh.setSpacing(2)
        for icon, tip, slot in (
                ('refresh', '重新解析', lambda: win._reparse_record(rec)),
                ('copy', '复制链接', lambda: (QGuiApplication.clipboard().setText(rec['url']), win.notify('已复制链接'))),
                ('trash', '删除这条记录', lambda: win._delete_parse(rec)),
                ('more', '重命名、移至分区…', None)):
            b = IconButton(icon, tip, size=30, icon_size=17)
            if slot:
                b.clicked.connect(slot)
            else:
                b.clicked.connect(lambda _=False, bb=b: win._parse_menu(rec, bb.mapToGlobal(QPoint(0, bb.height() + 4))))
            oh.addWidget(b)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(lambda pos: self.pick.isHidden() and win._parse_menu(rec, self.mapToGlobal(pos)))
        self.ops.setVisible(False)
        lay.addWidget(self.ops)

    def enterEvent(self, e):
        self.ops.setVisible(self.pick.isHidden())
        super().enterEvent(e)

    def leaveEvent(self, e):
        self.ops.setVisible(False)
        super().leaveEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            if not self.pick.isHidden():
                self.pick.click()
            else:
                self.win._reparse_record(self.rec)

    def paintEvent(self, e):
        if self.underMouse():
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(c('hover'))
            p.drawRoundedRect(QRectF(self.rect()), 10, 10)
