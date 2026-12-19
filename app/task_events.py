"""电脑版下载状态变化。界面只提供存盘、上传、提示等动作，这里不加载 Qt。"""
from . import core


def advance(previous, task, on_change):
    s = task.status
    prev = previous.get(task.id)
    if prev != s:
        previous[task.id] = s
        on_change(task, prev)


def on_status_changed(host, task, prev, warning):
    host._tasks_save_timer.start()
    s = task.status
    if s in (core.DONE, core.EXISTS) and prev is not None and prev not in (core.DONE, core.EXISTS):
        host._first_time_hint(task)
    if s in (core.DONE, core.EXISTS) and prev not in (core.DONE, core.EXISTS):
        if host.history and task.filepath:
            # 写历史（要读文件大小、写数据库）放到后台，写完再更新「已下载」标记、侧边栏和历史页
            host._bg(lambda: host.history.add(task), lambda _r: host._download_recorded(task), '写入下载历史')
        if s == core.DONE and getattr(task, 'cd2_target', None) and task.cd2_target == host.cd2_target():
            host.cloud_upload_task(task)
        elif not getattr(host, 'use_cd2', False) and getattr(task, 'cloud', False) and task.cloud_account and task.cloud_account == host.cloud_account():
            host.cloud_upload_task(task)
        if s == core.DONE:
            host._batch_done += 1
            if host.settings.notify_done and not host.isActiveWindow():
                host._tray_message('直播录好了' if task.live else '下载完成', task.video.title)
    elif s == core.FAILED and prev != core.FAILED:
        if host.settings.notify_done and not host.isActiveWindow():
            host._tray_message('下载失败', f'{task.video.title}\n{task.error}', warning)
    if s in (core.DONE, core.EXISTS, core.FAILED, core.CANCELED, core.PAUSED):
        host._check_all_done()
