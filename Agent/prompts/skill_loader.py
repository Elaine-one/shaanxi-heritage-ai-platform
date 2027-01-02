# -*- coding: utf-8 -*-
"""技能目录加载器，负责校验技能定义并按需提供正文和附属资源。

技能是**文件系统资产**：每个技能一个目录，内含 ``SKILL.md``（YAML frontmatter
+ markdown 正文），可选 ``references/``（按需读的文档）与 ``assets/``（产出物
模板）。目录布局与 frontmatter 字段见 ``Agent/skills/README.md``。

三级渐进加载（省上下文，不是省磁盘）：

- **Level 1 目录**：只取 frontmatter 的 ``name``/``description``，常驻模型上下文
  供**模型**决定用哪套技能；
- **Level 2 正文**：模型选定后由 ``load_skill`` 工具返回该技能的 ``SKILL.md`` 正文
  （正文里的 ``{{fragment:名称}}`` 占位行在装配期已展开为
  ``prompts.fragments`` 的规则文本——跨载体规则只维护一份，见 fragments 模块）；
- **Level 3 资源**：``references/``、``assets/`` 里的文件，需要时经同一工具按相对
  路径读取（只允许一层深，与规范一致）。

**本模块不做关键词匹配、不替模型选技能**——选择权归模型。frontmatter 用
PyYAML 解析，不自造解析器。

装配期即校验全部技能：技能写坏了要在启动时就知道，而不是等到某次对话才发现
目录少了一条。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from Agent.prompts.fragments import render_fragment

__all__ = [
    "SKILLS_ROOT",
    "SkillError",
    "SkillMetadata",
    "Skill",
    "FileSystemSkillLoader",
]

#: 技能根目录（``Agent/skills``）。
SKILLS_ROOT = Path(__file__).resolve().parents[1] / "skills"

_SKILL_FILE = "SKILL.md"
_FRONTMATTER_FENCE = "---"
_RESOURCE_DIRS = ("references", "assets")

#: 片段占位符：单独一行或行内 ``{{fragment:名称}}``，名称与
#: ``prompts.fragments.FRAGMENTS`` 键一致（大写/下划线）。
_FRAGMENT_PLACEHOLDER = re.compile(r"\{\{fragment:([A-Za-z0-9_]+)\}\}")


class SkillError(RuntimeError):
    """技能定义不合法（缺字段、名字与目录不一致、frontmatter 不可解析等）。"""


def _fail(path: Path, reason: str) -> "SkillError":
    return SkillError(f"技能定义不合法（{path}）：{reason}")


def _as_tool_list(value: Any) -> tuple[str, ...]:
    """``allowed-tools`` 同时接受 YAML 列表与逗号分隔字符串（两种写法都常见）。"""
    if value is None:
        return ()
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise TypeError("allowed-tools 必须是列表或逗号分隔字符串")
    return tuple(item.strip() for item in items if str(item).strip())


def _split_frontmatter(text: str, path: Path) -> tuple[dict, str]:
    """拆出 YAML frontmatter 与正文；frontmatter 必须是文件开头的一段 ``---``。"""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != _FRONTMATTER_FENCE:
        raise _fail(path, "缺少开头的 frontmatter（---）")
    for index in range(1, len(lines)):
        if lines[index].strip() == _FRONTMATTER_FENCE:
            raw = "".join(lines[1:index])
            try:
                meta = yaml.safe_load(raw) or {}
            except yaml.YAMLError as exc:
                raise _fail(path, f"frontmatter 不是合法 YAML：{exc}") from exc
            if not isinstance(meta, dict):
                raise _fail(path, "frontmatter 必须是键值映射")
            return meta, "".join(lines[index + 1:]).lstrip("\n")
    raise _fail(path, "frontmatter 没有结束的 ---")


def _list_resources(directory: Path) -> tuple[str, ...]:
    """列出可读资源（相对路径，一层深，稳定排序）。"""
    found: list[str] = []
    for folder in _RESOURCE_DIRS:
        base = directory / folder
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.is_file():
                found.append(path.relative_to(directory).as_posix())
    return tuple(found)


def _expand_fragments(body: str, path: Path) -> str:
    """展开正文中的 ``{{fragment:名称}}`` 占位符（装配期，fail-closed）。

    - 未注册名称 → ``SkillError``（技能写错要在启动时知道，不能把占位符
      原样喂给模型）；
    - 展开后仍残留 ``{{fragment:``（如名称用了非法字符没被匹配）→
      ``SkillError``——占位符语法写坏与未知名同罪。
    片段是纯常量、不含占位符，因此不存在递归/循环展开。
    """

    def _replace(match: "re.Match[str]") -> str:
        try:
            return render_fragment(match.group(1))
        except KeyError as exc:
            raise _fail(path, f"未知片段占位符 {match.group(0)}（{exc}）") from None

    expanded = _FRAGMENT_PLACEHOLDER.sub(_replace, body)
    if "{{fragment:" in expanded:
        raise _fail(path, "存在未展开的片段占位符（名称只能用大写字母/数字/下划线）")
    return expanded


@dataclass(frozen=True)
class SkillMetadata:
    """Level 1：常驻上下文的部分（只此两项进模型做路由）。"""

    name: str
    description: str
    version: str
    allowed_tools: tuple[str, ...]
    initial_tools: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Skill:
    """一个技能的完整定义（正文与资源清单在选定后才用得上）。"""

    metadata: SkillMetadata
    directory: Path
    body: str
    resources: tuple[str, ...]


class FileSystemSkillLoader:
    """扫描技能目录并按需提供内容（装配期校验，运行期只读）。"""

    def __init__(self, root: Path | str = SKILLS_ROOT) -> None:
        self._root = Path(root)
        self._skills: dict[str, Skill] = self._discover()

    # ── 发现与校验（装配期） ─────────────────────────────────────────────

    def _discover(self) -> dict[str, Skill]:
        if not self._root.is_dir():
            raise SkillError(f"技能根目录不存在：{self._root}")
        skills: dict[str, Skill] = {}
        for directory in sorted(p for p in self._root.iterdir() if p.is_dir()):
            skill_file = directory / _SKILL_FILE
            if not skill_file.is_file():
                raise _fail(directory, f"缺少 {_SKILL_FILE}")
            meta, body = _split_frontmatter(
                skill_file.read_text(encoding="utf-8"), skill_file,
            )
            name = str(meta.get("name") or "").strip()
            description = str(meta.get("description") or "").strip()
            if not name:
                raise _fail(skill_file, "frontmatter 缺少 name")
            if name != directory.name:
                raise _fail(skill_file, f"name（{name}）必须与目录名一致")
            if not description:
                raise _fail(skill_file, "frontmatter 缺少 description（模型据此选择技能）")
            if not body.strip():
                raise _fail(skill_file, "正文为空——技能没有可执行的指令")
            body = _expand_fragments(body, skill_file)
            if name in skills:
                raise _fail(skill_file, f"技能名重复：{name}")
            allowed = _as_tool_list(meta.get("allowed-tools"))
            initial = None
            if "initial-tools" in meta:
                initial = _as_tool_list(meta["initial-tools"])
                if not set(initial).issubset(allowed):
                    raise _fail(skill_file, "initial-tools 必须来自 allowed-tools")
            skills[name] = Skill(
                metadata=SkillMetadata(
                    name=name,
                    description=description,
                    version=str((meta.get("metadata") or {}).get("version", "")),
                    allowed_tools=allowed, initial_tools=initial,
                ),
                directory=directory,
                body=body,
                resources=_list_resources(directory),
            )
        if not skills:
            raise SkillError(f"技能根目录下没有任何技能：{self._root}")
        return skills

    # ── 读取 ───────────────────────────────────────────────────────────

    def catalogue(self) -> tuple[SkillMetadata, ...]:
        """Level 1：全部技能的元数据（稳定排序），进模型上下文供路由。"""
        return tuple(self._skills[name].metadata for name in sorted(self._skills))

    def load(self, name: str) -> Skill | None:
        """Level 2：按名字取完整技能；不存在返回 None（不抛错、不伪造）。"""
        return self._skills.get(name)

    def read_resource(self, name: str, relative_path: str) -> str | None:
        """Level 3：读某技能下的资源文件；技能或文件不存在返回 None。

        路径必须落在该技能已登记的资源清单内——不做路径拼接后直接打开，
        避免 ``../`` 之类越出技能目录（这些内容是喂给模型的，边界要收紧）。
        """
        skill = self._skills.get(name)
        if skill is None:
            return None
        normalized = relative_path.replace("\\", "/").lstrip("./")
        if normalized not in skill.resources:
            return None
        return (skill.directory / normalized).read_text(encoding="utf-8")
