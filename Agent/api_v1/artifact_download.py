"""已保存报告的唯一下载名称：报告标题 + 北京日期 + 版本。

与 MinIO 审计归档的文件名同源（:mod:`Agent.domain.plan_artifacts.report_naming`
的 :func:`report_display_basename` 单一实现），不含精确到秒的时间戳：
``简洁报告标题_YYYY-MM-DD_V版本.html``；历史无版本的报告（``metadata``
无 ``report_version``）不带版本段。
"""


def artifact_download_filename(artifact) -> str:
    metadata = getattr(artifact, "metadata", None) or {}
    version = metadata.get("report_version")
    try:
        version_int = int(version) if version is not None else None
    except (TypeError, ValueError):
        version_int = None
    from Agent.domain.plan_artifacts.report_naming import report_display_basename
    return report_display_basename(
        title=str(metadata.get("title") or "非遗旅行攻略"),
        created_at=str(getattr(artifact, "created_at", "") or ""),
        report_version=version_int,
    )
