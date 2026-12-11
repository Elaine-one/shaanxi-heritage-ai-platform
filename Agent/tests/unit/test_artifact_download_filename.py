from types import SimpleNamespace

from Agent.api_v1.artifact_download import artifact_download_filename


def test_filename_uses_saved_artifact_time_in_china_and_report_theme():
    artifact = SimpleNamespace(created_at="2026-12-05T04:23:14Z", metadata={"title": "宝鸡凤翔非遗五日游"})
    assert artifact_download_filename(artifact) == "2026-12-05_12-23-14_宝鸡凤翔非遗五日游.html"
    assert artifact_download_filename(artifact) == artifact_download_filename(artifact)


def test_filename_has_no_windows_path_or_header_characters():
    artifact = SimpleNamespace(created_at="invalid", metadata={"title": '../测试:"主题\r\n/<>|*?'})
    filename = artifact_download_filename(artifact)
    assert filename.startswith("时间未知_")
    assert all(char not in filename for char in '\\/:*?"<>|\r\n')
    assert filename.endswith('.html')
