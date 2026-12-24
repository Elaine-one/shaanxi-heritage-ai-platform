"""宿主页授权 Artifact 下载与 iframe 消息边界。"""
from pathlib import Path
import shutil
import subprocess
import re

import pytest

ROOT = Path(__file__).resolve().parents[4]


def test_host_download_behavior():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要已安装 Node；不自动安装")
    result = subprocess.run([
        node, str(ROOT / "Agent/tests/fixtures/report_download_behavior.js"),
        str(ROOT / "frontend/js/components/report-download.js"),
    ], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert "report download behavior passed" in result.stdout


def test_workbench_loads_download_controller_before_consumers():
    page = (ROOT / "frontend/pages/agent-workbench.html").read_text(encoding="utf-8")
    assert page.index("report-download.js") < page.index("pages/agent-workbench.js")
    assert 'sandbox="allow-scripts"' in page
    assert all("allow-same-origin" not in value for value in re.findall(r'sandbox="([^"]*)"', page))
