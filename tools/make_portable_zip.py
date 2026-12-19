"""免安装版 zip。新打包流程由 build_release.py 调用 find_personal 和 make_zip。

zip 里只能有程序文件。设置、登录信息、下载历史、日志、头像这类个人数据从 2.1 起都放在 %APPDATA%\\VideoDownloader，
程序文件夹里本来不该有；万一有（比如手动拷进去过），这里会列出来并且不生成 zip，免得发布出去。

用法：.venv\\Scripts\\python.exe tools\\make_portable_zip.py --dist <本次打包目录>
"""
import os
import re
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FOLDER_NAME = '链接解析下载器'
EXE_NAME = 'LinkDownloader.exe'          # exe 用英文名（中文 exe 名在部分电脑上一启动就闪退，见 build.spec）
OLD_EXE_NAME = FOLDER_NAME + '.exe'      # 2.7.0 及以前的 exe 名，不能再打进 zip

# 个人数据：文件名 / 文件夹名（不区分大小写）
_PERSONAL_FILES = re.compile(r'^(config\.json|history\.db(-journal|-wal|-shm)?|tasks\.json|retry_urls\.json|comment_exports\.json'
                             r'|jobs\.json|token\.bin|client\.json|accounts\.dat|bilibili[^/\\]*\.(bin|txt|json)|[^/\\]+\.log)$', re.I)
_PERSONAL_DIRS = {'cookies', 'logs', 'avatar', 'core_update', 'gdrive', 'cd2', 'pan', 'browser_profile'}


def find_personal(folder):
    """folder 里看起来像个人数据的文件 / 文件夹（相对路径列表）"""
    hits = []
    for dirpath, dirnames, filenames in os.walk(folder):
        rel_dir = os.path.relpath(dirpath, folder)
        in_internal = rel_dir.split(os.sep)[0] == '_internal'
        for d in list(dirnames):
            if not in_internal and d.lower() in _PERSONAL_DIRS:
                hits.append(os.path.normpath(os.path.join(rel_dir, d)) + os.sep)
                dirnames.remove(d)
        for f in filenames:
            if _PERSONAL_FILES.match(f) and not in_internal:
                hits.append(os.path.normpath(os.path.join(rel_dir, f)))
    return hits


def version():
    with open(os.path.join(ROOT, 'app', '__init__.py'), encoding='utf-8') as f:
        m = re.search(r"APP_VERSION\s*=\s*'([^']+)'", f.read())
    return m.group(1) if m else '0'


def make_zip(folder, out_path):
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp = out_path + '.tmp'
    with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for dirpath, _dirnames, filenames in os.walk(folder):
            for f in sorted(filenames):
                p = os.path.join(dirpath, f)
                z.write(p, os.path.join(FOLDER_NAME, os.path.relpath(p, folder)))
    os.replace(tmp, out_path)


def output_root(args):
    if '--dist' in args:
        index = args.index('--dist') + 1
        if index < len(args):
            folder = os.path.abspath(args[index])
            return os.path.dirname(folder) if os.path.basename(folder).lower() == 'installer' else folder
        raise SystemExit('--dist 后面需要本次打包目录')
    old = os.path.join(ROOT, 'dist')
    if os.path.isdir(old) and any(re.fullmatch('[0-9a-f]{8}-.+', f) for f in os.listdir(old)):
        raise SystemExit('有多次打包的目录，请用 --dist 指定打包脚本打印的路径')
    return old


def main():
    out_dir = output_root(sys.argv[1:])
    folder = os.path.join(out_dir, FOLDER_NAME)
    if not os.path.isfile(os.path.join(folder, EXE_NAME)):
        print(f'没有找到 {folder}\\{EXE_NAME}：先打包')
        return 1
    if os.path.exists(os.path.join(folder, OLD_EXE_NAME)):
        print(f'程序文件夹里还有旧的 {OLD_EXE_NAME}：删掉后重新运行打包')
        return 1
    hits = find_personal(folder)
    if hits:
        print('程序文件夹里有个人数据，没有生成 zip（请挪走后重新运行打包）：')
        for h in hits:
            print('  ' + h)
        return 1
    out = os.path.join(out_dir, 'installer', f'LinkDownloader-{version()}-windows.zip')
    if os.path.lexists(out) or os.path.lexists(out + '.tmp'):
        print('已有同名压缩包或临时文件，未覆盖')
        return 1
    make_zip(folder, out)
    print(f'免安装版：{os.path.relpath(out, ROOT)}（{os.path.getsize(out) / 1048576:.0f} MB）')
    return 0


if __name__ == '__main__':
    sys.exit(main())
