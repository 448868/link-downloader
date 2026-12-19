# PyInstaller 打包配置，由 tools/build_release.py 传入本次临时目录
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

hiddenimports = collect_submodules('yt_dlp_ejs') + ['curl_cffi']
# app/fonts：界面英文字体 VDSans / VDSerif（Hanken Grotesk、Source Serif 4 子集，OFL 授权）；界面图标用 QtSvg 渲染
datas = [('app/icon.ico', 'app'), ('app/fonts', 'app/fonts')] + collect_data_files('yt_dlp_ejs')
# 记下自带的 yt-dlp 版本：在线更新过的内核只有比它新时才用（app/core_update.py）
import os  # noqa: E402
import yt_dlp.version as _ytv  # noqa: E402
datas += collect_data_files('grpc', includes=['**/roots.pem'])
work = os.environ['LD_BUILD']
datas.append((os.path.join(work, 'assets', 'build-info.txt'), '.'))
datas += [(os.path.join('notices', name + '.txt'), 'notices') for name in ('common', 'windows')]
with open(os.path.join(work, 'ytdlp_version.txt'), 'w', encoding='utf-8') as _f:
    _f.write(_ytv.__version__)
datas.append((os.path.join(work, 'ytdlp_version.txt'), '.'))
# 记下自带的依赖库版本：在线更新内核前核对新内核的要求，对不上就不装（app/core_update.py 的 dep_conflicts）
import json  # noqa: E402
from importlib import metadata as _md  # noqa: E402
_deps = {}
for _name in ('curl-cffi', 'websockets', 'requests', 'urllib3', 'certifi', 'brotli', 'mutagen', 'pycryptodomex'):
    try:
        _deps[_name] = _md.version(_name)
    except _md.PackageNotFoundError:
        pass
with open(os.path.join(work, 'bundled_deps.json'), 'w', encoding='utf-8') as _f:
    json.dump(_deps, _f)
datas.append((os.path.join(work, 'bundled_deps.json'), '.'))

excludes = ['grpc_tools', 'tkinter', 'unittest', 'pydoc', 'PySide6.QtNetwork', 'PySide6.QtQml', 'PySide6.QtQuick',
            'PySide6.QtSql', 'PySide6.QtTest', 'PySide6.QtXml', 'PySide6.QtOpenGL', 'PySide6.QtPdf',
            'PySide6.QtDBus', 'PySide6.QtConcurrent', 'PySide6.QtPrintSupport']

# 网盘解析下载引擎（Go 编写，源码在 pan/；打包.bat 会先编译它）放进 _internal，由 app/pan.py 启动
binaries = [(os.path.join(work, 'pan-engine.exe'), '.')]
# 识别二维码的 zxing-cpp（app/qr_import.py 里用到才导入）：它的 VC 运行库放在包外的 zxing_cpp.libs，要单独带上
from PyInstaller.utils.hooks import collect_delvewheel_libs_directory  # noqa: E402
hiddenimports.append('zxingcpp')
datas, binaries = collect_delvewheel_libs_directory('zxingcpp', libdir_name='zxing_cpp.libs', datas=datas, binaries=binaries)

a = Analysis(['main.py'], pathex=['.'], hiddenimports=hiddenimports, datas=datas, binaries=binaries, excludes=excludes)
# api-ms-win-*.dll、ucrtbase.dll 是 Windows 10 起系统自带的运行库，自己带的那份系统根本不用。它们和系统文件同名，安装时
# 偏偏写不进去（两例反馈都是「MoveFile 失败，错误代码 5」，多半是杀毒软件拦的），所以不带了
a.binaries = [b for b in a.binaries if not os.path.basename(b[0]).lower().startswith(('api-ms-win-', 'ucrtbase'))]
import sys  # noqa: E402
sys.path.insert(0, os.path.join(SPECPATH, 'tools'))
import notices  # noqa: E402
notices.check_analysis(a.pure + a.binaries + a.datas, os.path.join(work, 'pan-engine.exe'))
pyz = PYZ(a.pure)
# exe 用英文名：exe 文件名是中文时，部分电脑一启动约 5 秒就闪退（DirectWrite 抛异常，见 GitHub #5、#21），
# 改成英文名就好；文件夹名是中文没关系，所以文件夹、快捷方式、窗口标题照旧叫「链接解析下载器」
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='LinkDownloader', icon='app/icon.ico',
          console=False, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name='链接解析下载器', upx=False)
