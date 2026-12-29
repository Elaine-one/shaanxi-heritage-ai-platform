"""已保存报告的唯一下载名称：报告标题 + 北京日期 + 版本。

与 MinIO 审计归档键共用 :mod:`Agent.domain.plan_artifacts.report_naming`
的 :func:`report_display_basename` 词干（单一实现），不含精确到秒的时间戳：
``简洁报告标题_YYYY-MM-DD_V版本.html``；历史无版本的报告（``metadata``
无 ``report_version``）不带版本段。归档键在该词干后恒追加 artifact 后缀
（见 ``report_archive_object_key``），故归档文件名与下载名并不相同。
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
