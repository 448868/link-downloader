"""Exercise the packaged Windows app against an isolated, local CD2 stub."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def main(exe):
    from test_cd2 import TestCD2, c, config, profile
    assert c.HOME.is_relative_to(Path(profile.name))
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    test = TestCD2()
    test.setUp()
    try:
        settings = config.Settings(cloud_service='cd2', cd2_sync_metadata=True, cd2_upload=True,
                                   cd2_url=test.url, cd2_configured=True, tour_shown=True, hotkey='',
                                   auto_parse_clipboard=False, auto_core_update=False,
                                   check_core_update=False, check_app_update=False)
        c.HOME.mkdir(parents=True, exist_ok=True)
        settings.save()
        c.save_token(test.url, 'fake-only')
        sub = test.path.with_suffix('.srt')
        sub.write_text('1\n00:00:00,000 --> 00:00:00,900\n测试字幕\n', encoding='utf8')
        subprocess.run([str(exe.parent / 'ffmpeg' / 'ffmpeg.exe'), '-v', 'error', '-y',
                        '-f', 'lavfi', '-i', 'color=c=blue:s=320x180:d=1', '-i', str(sub),
                        '-c:v', 'libx264', '-c:s', 'mov_text', str(test.path)], check=True)
        queue = c.Queue()
        meta = c.archive.metadata('B站', '测试', '作者', '180p', {'uid': '99', 'id': 'BV11x411K7CN'})
        queue.add(test.path, [], 'task:10', test.url, '/', (test.path.stem, 'bundle'), test.scope, meta)
        test.job = next(iter(queue.jobs.values()))
        expected = c.archive.BASE + '/B站/作者 [UID-99]/测试 [BV11x411K7CN] [180p].mp4'
        sent = {}
        original = test.respond

        def handle(method, req, ctx):
            if method == 'GetSubFiles':
                test.calls.append(method)
                files = [f for f in test.files if f.fullPathName.rsplit('/', 1)[0] == test.scope + req.path]
                return iter([c.pb.SubFilesReply(subFiles=files)])
            if method == 'CreateFile':
                test.job['dest'] = c.join(req.parentPath, req.fileName)
                test.data.clear()
            if method == 'CloseFile':
                dest = test.job['dest']
                sent[dest] = bytes(test.data)
                test.files.append(c.pb.CloudDriveFile(
                    name=dest.rsplit('/', 1)[1], fullPathName=test.scope + dest, size=len(test.data),
                    isCloudFile=True, fileHashes={2: hashlib.sha1(test.data).hexdigest()}))
            return original(method, req, ctx)

        test.respond = handle
        for launch in range(2):
            test.calls.clear()
            proc = subprocess.Popen([str(exe)], creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                for _ in range(100):
                    time.sleep(.25)
                    assert proc.poll() is None, proc.returncode
                    if ('GetSubFiles' in test.calls and c.Queue().rows()[0]['state'] == c.DONE
                            and list(c.HOME.rglob('uploaded.sha1'))):
                        break
                else:
                    raise AssertionError(test.calls)
                assert test.calls.count('CreateFile') == 2 * (1 - launch)
                assert sent[expected] == test.path.read_bytes()
                assert any('/链接解析下载器/元数据/videos-' in f.fullPathName for f in test.files)
                doc = json.loads(next(data for path, data in sent.items() if path.endswith('.json')))
                assert doc['files'][0]['path'] == expected and doc['files'][0]['media']['subtitle']
                assert c.Queue().rows()[0]['dest'] == expected
                print(f'Launch {launch+1} verified, writes={test.calls.count("CreateFile")}')
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(8)
    finally:
        test.doCleanups()


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve(strict=True))
