"""Move only verified files in the current token's archive. No cloud delete RPC."""
import re
from . import archive
from . import cd2_pb2 as pb

STAGE = ['链接解析下载器', '归档中转']


def guard(client, scope, stop):
    from .cd2 import Problem
    if stop.is_set() or client.scoped_root() != scope or stop.is_set():
        raise Problem('队列暂停或令牌根目录已变化，请核对后重试')


def lookup(client, scope, path):
    from .cd2 import Problem, DirectoryMissing, join
    parent, name = path.rsplit('/', 1)
    try:
        files = client.files(join(parent))
    except DirectoryMissing:
        return None
    found = [f for f in files if f.fullPathName in (path, scope + path)
             or f.name.casefold() == name.casefold()]
    if not found:
        return None
    if len(found) != 1 or found[0].fullPathName not in (path, scope + path):
        raise Problem('目标存在重名或大小写冲突，无法唯一定位')
    return found[0]


def fingerprint(f):
    from .cd2 import Problem
    sha = f.fileHashes.get(2, '').strip().lower() if f else ''
    if (not f or f.isDirectory or f.isLocal or not f.isCloudFile or f.size <= 0
            or not re.fullmatch('[a-f0-9]{40}', sha)):
        raise Problem('云端文件尚未提供完整指纹，暂不覆盖')
    return [f.id, f.size, sha]


def move(client, scope, source, parent, policy, stop):
    from .cd2 import Problem
    guard(client, scope, stop)
    result = client.call('MoveFile', pb.MoveFileRequest(
        theFilePaths=[source], destPath=parent, conflictPolicy=policy, moveAcrossClouds=False),
        pb.FileOperationResult)
    if not result.success:
        raise Problem('云端移动未完成，请检查移动权限和目标冲突后重试')


def normalize(queue, j, source, target, stop):
    from .cd2 import Problem, DONE, join
    client, scope = queue.client, j['scope']
    if not archive.inside(source) or not archive.inside(target):
        raise Problem('超出视频工作区')
    srcdir, oldname = source.rsplit('/', 1)
    destdir, name = target.rsplit('/', 1)
    middle = join(srcdir, name)
    if client.verify(dict(j, dest=source))[0] != DONE:
        raise Problem('原文件尚未通过核验，未移动')
    if lookup(client, scope, target):
        raise Problem('归档位置已被占用，请重新核对')
    client.prepare('/', destdir.split('/')[1:], name, scope)
    queue.update(j, relocating=source, note='已匹配文件，正在云端归档')
    if oldname != name:
        if lookup(client, scope, middle):
            raise Problem('原目录已有同名文件，未执行重命名')
        if client.verify(dict(j, dest=source))[0] != DONE:
            raise Problem('旧文件状态已变化，未执行重命名')
        guard(client, scope, stop)
        result = client.call('RenameFile', pb.RenameFileRequest(theFilePath=source, newName=name),
                             pb.FileOperationResult)
        if not result.success:
            raise Problem('无法重命名，请检查 CD2 重命名权限')
        queue.update(j, relocating=middle)
    if srcdir != destdir:
        if client.verify(dict(j, dest=middle))[0] != DONE:
            raise Problem('重命名后尚未核验，稍后重试')
        if stop.wait(2):
            raise InterruptedError
        move(client, scope, middle, destdir, pb.MoveFileRequest.Skip, stop)
    if client.verify(dict(j, dest=target))[0] != DONE:
        raise Problem('归档后未核验通过，请重试')
    return source


def publish(client, row, stop):
    """After staging, detect an already committed move before attempting an overwrite."""
    from .cd2 import Problem, DONE, CHECK, join
    target, scope = row['planned'], row['scope']
    if (not archive.inside(target) or row['dest'] != join('/', *STAGE, target.rsplit('/', 1)[1])
            or row['root'] != '/'):
        raise Problem('替换位置无效')
    guard(client, scope, stop)
    current = lookup(client, scope, target)
    final = dict(row, dest=target)
    if not (current and archive.matches(current, target, scope, row['identity'][2], row['sha1'])):
        if fingerprint(current) != row['replace_old']:
            raise Problem('原文件已变化，已停止覆盖并保留中转文件')
        state, note = client.verify(row)
        if state != DONE:
            return CHECK, '中转文件待核验 · ' + note
        if fingerprint(lookup(client, scope, target)) != row['replace_old']:
            raise Problem('覆盖前目标发生变化，保留中转文件')
        move(client, scope, row['dest'], target.rsplit('/', 1)[0], pb.MoveFileRequest.Overwrite, stop)
    if client.verify(final)[0] != DONE:
        return CHECK, '等待替换后的目标文件核验'
    row.update(dest=target, parts=target.split('/')[1:-1], replaced=True, replace_old=None)
    return DONE, '已覆盖旧版本 · 云端大小和 SHA-1 已验证'
