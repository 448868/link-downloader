"""Build only the Windows CD2 portable app, reusing fixed output paths."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZipFile

from make_portable_zip import EXE_NAME, FOLDER_NAME, find_personal, make_zip

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / 'build' / 'desktop'
DIST = ROOT / 'dist' / 'CD2'
APP = DIST / FOLDER_NAME
ZIP = ROOT / 'dist' / 'installer' / 'LinkDownloader-CD2.zip'


def validate():
    for folder in (WORK, APP, ZIP):
        if folder.resolve() != folder:
            raise SystemExit(f'输出路径不能是链接或联接目录 {folder}')
    if APP.exists() and any(APP.iterdir()):
        if find_personal(APP) or not ZIP.is_file():
            raise SystemExit('先核对现有输出目录和便携包')
        with ZipFile(ZIP) as package:
            for path in APP.rglob('*'):
                if path.is_symlink() or getattr(path, 'is_junction', lambda: False)():
                    raise SystemExit(f'输出中存在链接 {path}')
                if path.is_file():
                    name = path.relative_to(DIST).as_posix()
                    if name not in package.namelist() or package.read(name) != path.read_bytes():
                        raise SystemExit(f'现有输出目录中有额外或修改过的文件 {name}')


def package():
    if find_personal(APP) or not (APP / EXE_NAME).is_file():
        raise SystemExit('程序目录包含个人数据或缺少主程序')
    subprocess.run([sys.executable, 'tools/check_cd2_portable.py', APP / EXE_NAME], check=True)
    make_zip(str(APP), str(ZIP))
    with ZipFile(ZIP) as z:
        if z.testzip() is not None:
            raise SystemExit('压缩包校验失败')
    print(ZIP, hashlib.sha256(ZIP.read_bytes()).hexdigest())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--package-only', action='store_true')
    args = parser.parse_args()
    os.chdir(ROOT)
    if not args.package_only:
        validate()
        assets = WORK / 'assets'
        assets.mkdir(parents=True, exist_ok=True)
        commit = subprocess.check_output(['git', 'rev-parse', '--short', 'HEAD'])
        (assets / 'build-info.txt').write_bytes(b'CD2 desktop ' + commit)
        subprocess.run(['go', 'build', '-buildvcs=true', '-tags', 'nowebtorrent,purego_utp,nosqlite', '-trimpath',
                        '-ldflags', '-s -w', '-o', WORK / 'pan-engine.exe', './cmd/pan-engine'],
                       cwd=ROOT / 'pan', check=True)
        subprocess.run([sys.executable, '-m', 'PyInstaller', 'build.spec', '--distpath', DIST,
                        '--workpath', WORK / 'pyi', '--noconfirm'], check=True,
                       env=dict(os.environ, LD_BUILD=str(WORK), PYINSTALLER_CONFIG_DIR=str(ROOT / '.venv/pyi')))
        shutil.copytree(ROOT / 'ffmpeg', APP / 'ffmpeg')
    package()


if __name__ == '__main__':
    main()
