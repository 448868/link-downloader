"""软件更新的界面（电脑版）。

- UpdateHint：侧边栏左下角头像上方的小条「新版本 2.5.0 · 查看」。启动时查到新版本只显示它，不弹窗。
- UpdateDialog：点开后的更新窗口。顶部是星芒图标、「链接解析下载器 x.y.z」和一行灰色小字（当前版本 · 发布日期 ·
  安装包大小）；中间是按「新功能 / 改进 / 修复」分组的更新内容（多了在窗口里滚动，不截断）；底部是
  「下载并安装 / 以后再说 / 跳过此版本」、「在 GitHub 查看完整说明」和「用镜像下载」。
- 应用内更新：点「下载并安装」后在窗口里显示进度，下载 -windows-setup.exe，用 GitHub 给出的 sha256 核对，
  通过后启动安装程序并退出软件；核对不通过绝不运行。便携版（解压即用的 zip）、从源码运行、
  GitHub 没给校验值时，按钮是「去下载页」。
- 用镜像下载：安装版还是在窗口里下载，只是换成镜像的地址（照样核对 GitHub 给的 sha256）；
  免安装版用浏览器打开镜像对应的地址。对应文件没有校验值时，只打开发布说明。
"""
import datetime
import errno
import html
import os
import re
import subprocess
import sys
import threading

from PySide6.QtCore import QObject, QRectF, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from . import APP_NAME, APP_VERSION, app_update, icons, proc_job, ui
from .config import DATA, ROOT
from .theme import c

UPDATE_DIR = os.path.join(DATA, 'update')       # 下载的安装包放这里，装完下次启动时清掉


def fmt_size(n):
    if not n:
        return ''
    mb = n / 1024 / 1024
    return f'{mb:.0f} MB' if mb >= 10 else f'{mb:.1f} MB'


def fmt_date(iso):
    """GitHub 的发布时间（UTC，2026-11-10T08:00:00Z）→ 本地的「11 月 10 日」；不是今年的带上年份。"""
    try:
        t = datetime.datetime.fromisoformat((iso or '').replace('Z', '+00:00')).astimezone()
    except ValueError:
        return ''
    year = f'{t.year} 年 ' if t.year != datetime.datetime.now().year else ''
    return f'{year}{t.month} 月 {t.day} 日'


def _mix(fg, bg, k):
    """两种颜色按比例混合成一个不透明的颜色（富文本里的底色不好用半透明）。"""
    return QColor(round(fg.red() * k + bg.red() * (1 - k)), round(fg.green() * k + bg.green() * (1 - k)),
                  round(fg.blue() * k + bg.blue() * (1 - k))).name()


def rich(text):
    """发布说明里的一条 → 富文本：**粗体**、`行内代码`、[文字](链接) 只留文字。"""
    out = html.escape(text, quote=False)
    out = re.sub(r'\[([^\]]+)\]\((?:[^)]+)\)', r'\1', out)
    code_bg = _mix(c('text'), c('panel'), 0.08)
    out = re.sub(r'`([^`]+)`', lambda m: f'<span style="font-family: Consolas, \'Cascadia Mono\', monospace; '
                                         f'background-color: {code_bg};">&nbsp;{m.group(1)}&nbsp;</span>', out)
    out = re.sub(r'\*\*([^*]+)\*\*', lambda m: f'<span style="font-weight: 600; color: {c("text").name()};">'
                                               f'{m.group(1)}</span>', out)
    return out


def installed_copy():
    """是不是用安装包装的（程序文件夹里有卸载程序）：只有这种才能用新的安装包直接升级。"""
    return bool(getattr(sys, 'frozen', False)) and os.path.exists(os.path.join(ROOT, 'unins000.exe'))


def can_install(rel):
    # CD2 builds only link to the upstream release notes.
    return False


def clean_downloads():
    """清掉已经用不上的安装包（版本不比现在新的：说明已经装好了）。后台调用。"""
    try:
        names = os.listdir(UPDATE_DIR)
    except OSError:
        return
    for name in names:
        m = re.match(r'LinkDownloader-(\d+(?:\.\d+)*)-windows-setup\.exe(\.(?:\d+\.)?part)?$', name)
        if m and (m.group(2) or app_update._norm(m.group(1)) <= app_update._norm(APP_VERSION)):
            try:
                os.remove(os.path.join(UPDATE_DIR, name))
            except OSError:
                pass


def run_installer(path):
    """启动安装程序（它不跟着软件一起退出）。/SILENT：不用再点一遍「下一步」，只显示安装进度，装完自动打开新版。"""
    with proc_job.detached():
        try:
            subprocess.Popen([path, '/SILENT', '/NORESTART'], close_fds=True,
                             creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))
        except OSError:
            os.startfile(path, 'open', '/SILENT /NORESTART')


class UpdateHint(ui._HoverButton):
    """侧边栏底部的小条：「新版本 2.5.0 · 查看」。侧边栏收起时只剩一个图标。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.collapsed = False
        self.version = ''
        self.setFixedHeight(34)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFont(ui.px_font(13))

    def set_version(self, version):
        self.version = version
        self.setText(f'新版本 {version} · 查看')        # 文字是自己画的；这里设上是给读屏软件 / 界面自动化用的
        self.setToolTip(f'{APP_NAME} 有新版本 {version}（当前 {APP_VERSION}），点这里查看更新内容')
        self.update()

    def set_collapsed(self, on):
        self.collapsed = on
        self.update()

    def sizeHint(self):
        return QSize(40, 34)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0, 1, 0, -1)
        fill = QColor(c('tint_accent'))
        if self.isDown() or self._hov():
            fill.setAlpha(min(255, round(fill.alpha() * 1.5)))
        p.setPen(Qt.NoPen)
        p.setBrush(fill)
        p.drawRoundedRect(r, 9, 9)
        if self.collapsed:
            icons.paint(p, 'arrow_up', QRectF((self.width() - 16) / 2, (self.height() - 16) / 2, 16, 16), c('accent'), 2)
            return
        icons.paint(p, 'arrow_up', QRectF(11, (self.height() - 15) / 2, 15, 15), c('accent'), 2)
        p.setPen(c('accent'))
        p.setFont(self.font())
        text = ui.px_metrics(13).elidedText(f'新版本 {self.version} · 查看', Qt.ElideRight, self.width() - 36 - 8)
        p.drawText(QRectF(36, 0, self.width() - 44, self.height()), int(Qt.AlignVCenter | Qt.AlignLeft), text)


class _Notes(ui.SmoothScrollArea):
    """更新内容：不多时有多高就多高，多了最高 MAX_H，在里面滚动。"""
    MAX_H = 340

    def __init__(self, content, inner_width):
        super().__init__()
        self.inner = inner_width
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.viewport().setAutoFillBackground(False)
        self.setWidget(content)
        self.verticalScrollBar().setSingleStep(24)
        self.setMinimumHeight(60)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

    def sizeHint(self):
        w = self.widget()
        lay = w.layout()
        inner = self.inner - ui.SCROLL_LANE         # 右边一直留着滚动条的位置，内容实际只有这么宽
        h = lay.totalHeightForWidth(inner) if lay.hasHeightForWidth() else w.sizeHint().height()
        return QSize(self.inner, min(self.MAX_H, h))


GITHUB, MIRROR = ' GitHub ', '镜像'          # 从哪下载（拼在中文里，英文两边空一格）


def download_error(e, where):
    """安装包没下下来：给用户看的原因。"""
    if where == MIRROR and getattr(e, 'code', 0) == 404:
        return '镜像上还没有这个版本（刚发布的几分钟里还在同步）。过一会儿再试，或者用 GitHub 下载。'
    if isinstance(e, OSError) and e.errno == errno.ENOSPC:          # 这两种换个地方下也没用。连不上的错误都包在 URLError 里，没有 errno
        return f'磁盘满了，安装包存不下。{os.path.splitdrive(UPDATE_DIR)[0]} 盘腾出一些空间再试。'.replace(': 盘', ' 盘')
    if isinstance(e, PermissionError) and e.errno == errno.EACCES:
        return '安装包写不进硬盘（文件正被别的程序占用，或者被杀毒软件拦住了）。过一会儿再试，还不行就点「去下载页」手动下载。'
    if isinstance(e, OSError):          # 连不上、超时、中途断线
        return (f'从{where}下载没成功（{getattr(e, "reason", None) or e}）。' +
                ('可以再试一次，或者用 GitHub 下载。' if where == MIRROR else '可以点「重试」，或者用镜像下载。'))
    return str(e) or type(e).__name__


class _Sig(QObject):                # 第一个都是「第几次下载」：取消以后旧的线程可能还没停，它发来的不算
    progress = Signal(int, float)
    done = Signal(int, str, str)    # (第几次, 安装包路径, 错误)


class UpdateDialog(ui.Dialog):
    """exec() 返回：'install'（安装包已经下载并核对好，路径在 self.installer）/ 'skip'（跳过此版本）/
    None（以后再说、关掉）。"""
    WIDTH = 580

    def __init__(self, host, rel, proxy=''):
        super().__init__(host, f'{APP_NAME} {rel["version"]}', width=self.WIDTH)
        self.rel, self.proxy = rel, proxy
        self.installer = ''
        self._run = 0                   # 第几次下载；取消、关窗口时也加一，正在下的那次就知道该停了
        self._busy = False
        self.title.setWordWrap(False)
        self.head.insertWidget(0, ui.Spark(30))
        bits = [f'当前 {APP_VERSION}']
        if fmt_date(rel.get('published')):
            bits.append(f'发布于 {fmt_date(rel["published"])}')
        if rel.get('size'):
            bits.append(f'安装包 {fmt_size(rel["size"])}')
        sub = QLabel(' · '.join(bits))
        sub.setObjectName('dialogSub')
        self.body.setSpacing(0)
        self.body.addWidget(sub)
        self.body.addSpacing(14)
        self.body.addWidget(ui.HLine())
        self.body.addSpacing(4)
        self.notes = _Notes(self._notes_widget(rel.get('sections') or []), self.WIDTH - 52)
        self.body.addWidget(self.notes, 1)
        self.body.addSpacing(4)
        self.body.addWidget(ui.HLine())
        self.body.addSpacing(8)
        link = QPushButton('在 GitHub 查看完整说明')
        link.setObjectName('link')
        link.setCursor(Qt.PointingHandCursor)
        link.setFocusPolicy(Qt.NoFocus)
        link.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(rel['page'])))
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(link)
        row.addStretch(1)
        self.direct = can_install(rel)
        self.mirror = (rel.get('mirror') if installed_copy() else rel.get('mirror_zip') or rel.get('mirror')) or ''
        self.mirror_btn = QPushButton('下载慢、打不开？用镜像下载')
        self.mirror_btn.setObjectName('link')
        self.mirror_btn.setCursor(Qt.PointingHandCursor)
        self.mirror_btn.setFocusPolicy(Qt.NoFocus)
        self.mirror_btn.setToolTip('新版本刚发布的几分钟里镜像可能还没有，打不开就过一会儿再试')
        self.mirror_btn.clicked.connect(self._go_mirror)
        row.addWidget(self.mirror_btn)
        self.body.addLayout(row)
        self.mirror_btn.setVisible(bool(self.mirror))
        # 下载进度（点了「下载并安装」才出现）
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.progress.hide()
        self.status = QLabel('')
        self.status.setObjectName('dialogSub')
        self.status.setWordWrap(True)
        self.status.hide()
        self.body.addSpacing(6)
        self.body.addWidget(self.progress)
        self.body.addSpacing(6)
        self.body.addWidget(self.status)
        self.skip_btn = self.add_button('跳过此版本', 'skip', 'link', left=True)
        self.later_btn = self.add_button('以后再说')
        self.go_btn = self.add_button('下载并安装' if self.direct else '去下载页', 'go', 'primary')
        for b, fn in ((self.go_btn, self._go), (self.later_btn, self._later)):
            b.clicked.disconnect()
            b.clicked.connect(fn)
        if not self.direct:
            self._set_status('CD2 定制版仅提示官方更新。安装官方版会覆盖定制功能。')
        self.sig = _Sig()
        self.sig.progress.connect(self._on_progress)
        self.sig.done.connect(self._on_done)
        self.closed.connect(self._on_closed)

    # 更新内容 ----------------------------------------------------------
    def _notes_widget(self, sections):
        w = QWidget()
        w.setObjectName('clear')
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 6, 10, 8)
        v.setSpacing(0)
        text2 = c('text2').name()
        first = True
        for sec in sections:
            if sec.get('title'):
                if not first:
                    v.addSpacing(10)
                t = QLabel(sec['title'])
                t.setObjectName('updGroup')
                v.addWidget(t)
                v.addSpacing(2)
            for item in sec.get('items') or []:
                row = QHBoxLayout()
                row.setContentsMargins(0, 0, 0, 0)
                row.setSpacing(0)
                dot = QLabel('•')
                dot.setObjectName('updItem')
                dot.setFixedWidth(16)
                dot.setAlignment(Qt.AlignTop | Qt.AlignLeft)
                row.addWidget(dot, 0, Qt.AlignTop)
                lab = QLabel(f'<span style="color: {text2};">{rich(item)}</span>')
                lab.setObjectName('updItem')
                lab.setTextFormat(Qt.RichText)
                lab.setWordWrap(True)
                lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
                row.addWidget(lab, 1)
                v.addLayout(row)
            first = False
        if first:
            empty = QLabel('这个版本没有写更新说明，可以到 GitHub 上看看。')
            empty.setObjectName('updItem')
            empty.setWordWrap(True)
            v.addWidget(empty)
        v.addStretch(1)
        return w

    # 按钮 --------------------------------------------------------------
    def _set_status(self, text, error=False):
        self.status.setText(text)
        self.status.setObjectName('metaError' if error else 'dialogSub')
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)
        self.status.setVisible(bool(text))
        if self.isVisible():
            self._layout()

    def _later(self):
        if self._busy:                  # 下载中：这个按钮是「取消」。不等下载的线程：卡在连接时它要一分钟后超时了才会停
            self._run += 1
            self._finished('', 'cancel')
            return
        self.finish(None)

    def _go(self):
        if not self.direct:
            QDesktopServices.openUrl(QUrl(self.rel['page']))
            self.finish(None)
            return
        self._download(self.rel, GITHUB)

    def _go_mirror(self):
        if not self.direct:             # 窗口不关：镜像打不开时还能点「去下载页」
            digest = self.rel.get('zip_digest' if self.mirror == self.rel.get('mirror_zip') else 'digest')
            if not digest:
                QDesktopServices.openUrl(QUrl(self.rel['page']))
                self._set_status('这个文件没有校验值，已在浏览器里打开发布说明。')
                return
            QDesktopServices.openUrl(QUrl(self.mirror))
            self._set_status('已经在浏览器里打开镜像的下载地址。新版本刚发布的几分钟里镜像可能还没有，打不开就过一会儿再试，或者点「去下载页」。')
            return
        self._download(dict(self.rel, download=self.mirror), MIRROR)

    def _download(self, rel, where):
        self._busy = True
        self._run += 1
        self._where = where
        self.scrim_closes = False       # 下载到一半，不小心点到外面不要关
        self.skip_btn.hide()
        self.mirror_btn.hide()
        self.go_btn.setEnabled(False)
        self.go_btn.setText('正在下载…')
        self.later_btn.setText('取消')
        self.progress.setValue(0)
        self.progress.show()
        self._set_status(f'正在连接{where}…')
        run, proxy, sig = self._run, self.proxy, self.sig

        def work():
            path, error = '', ''
            try:
                path = app_update.download_installer(rel, UPDATE_DIR, lambda p: sig.progress.emit(run, p), lambda: self._run != run,
                                                     proxy=proxy)
            except InterruptedError:
                return
            except Exception as e:  # noqa: BLE001
                error = download_error(e, where)
            if self._run == run:
                sig.done.emit(run, path, error)
        threading.Thread(target=work, daemon=True).start()

    def _on_progress(self, run, frac):
        if run != self._run:
            return
        self.progress.setValue(round(frac * 1000))
        size = self.rel.get('size') or 0
        self.status.setText(f'正在下载 {frac * 100:.0f}%' + (f' · {fmt_size(size * frac) or "0 MB"} / {fmt_size(size)}'
                                                           if size else ''))

    def _on_done(self, run, path, error):
        if run == self._run:
            self._finished(path, error)

    def _finished(self, path, error):
        self._busy = False
        self.scrim_closes = True
        self.later_btn.setText('以后再说')
        self.go_btn.setEnabled(True)
        if path:
            self.installer = path
            self.finish('install')
            return
        self.progress.hide()
        self.skip_btn.show()
        self.mirror_btn.setVisible(bool(self.mirror))
        if error == 'cancel':
            self.go_btn.setText('下载并安装')
            self._set_status('')
            return
        # 下载失败或者校验不通过：安装包已经删掉了，没有运行
        self.go_btn.setText('用 GitHub 下载' if self._where == MIRROR else '重试')
        self._set_status(f'{error}', error=True)
        if not getattr(self, '_page_btn', None):
            self._page_btn = QPushButton('去下载页')
            self._page_btn.setCursor(Qt.PointingHandCursor)
            self._page_btn.setFocusPolicy(Qt.NoFocus)
            self._page_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(self.rel['page'])))
            self.bar.insertWidget(self.bar.indexOf(self.later_btn), self._page_btn)
            self._layout()

    def _on_closed(self):
        self._run += 1                  # 按 Esc 关掉的：正在下载的话停下来
