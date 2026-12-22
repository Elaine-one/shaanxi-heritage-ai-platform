from types import SimpleNamespace

from Agent.api_v1.artifact_download import artifact_download_filename


def test_filename_is_title_beijing_date_and_version():
    artifact = SimpleNamespace(created_at="2026-12-05T04:23:14Z",
                               metadata={"title": "宝鸡凤翔非遗五日游",
                                         "report_version": 2})
    # 北京日期归日（UTC 04:23 → 北京 12:23 → 2026-12-05），无精确时间戳。
    assert artifact_download_filename(artifact) == "宝鸡凤翔非遗五日游_2026-12-05_V2.html"
    assert artifact_download_filename(artifact) == artifact_download_filename(artifact)


def test_filename_without_version_keeps_title_and_date():
    artifact = SimpleNamespace(created_at="2026-12-05T16:23:14+00:00",
                               metadata={"title": "宝鸡凤翔非遗五日游"})
    # UTC 16:23 → 北京次日 00:23 → 归日 2026-12-06。
    assert artifact_download_filename(artifact) == "宝鸡凤翔非遗五日游_2026-12-06.html"


def test_filename_has_no_windows_path_or_header_characters():
    artifact = SimpleNamespace(created_at="2026-12-05T04:23:14Z",
                               metadata={"title": '../测试:"主题\r\n/<>|*?'})
    filename = artifact_download_filename(artifact)
    assert all(char not in filename for char in '\\/:*?"<>|\r\n')
    assert filename.endswith('.html')
    assert "测试" in filename and "主题" in filename
