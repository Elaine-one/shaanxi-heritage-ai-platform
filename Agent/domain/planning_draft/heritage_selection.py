"""把用户点选的项目卡绑定到当前用户草稿中的真实项目，不信任模型 ID。"""
from Agent.domain.planning_draft.planning import UserFavoriteEntry

USE_FAVORITES = "按我的收藏推荐"


def selection_entries(draft, interaction, answer, *, options=None):
    """未知/重名/伪造/混合默认选项拒绝；返回手选与其余收藏快照。

    ``options`` 用于**批量题的按题校验**（每题自带 options）；缺省沿用
    单题顶层的 ``interaction.options``（既有语义）。
    """
    entries = tuple(draft.manual_preferences) + tuple(draft.favorite_preferences)
    labels = {}
    for entry in entries:
        label = " · ".join((entry.name, entry.category, entry.region))
        labels.setdefault(label, []).append(entry)
    options = tuple(options) if options is not None else tuple(interaction.options or ())
    if answer == USE_FAVORITES and answer in options:
        selected = []
    else:
        tokens = answer.split("、")
        if not tokens or len(set(tokens)) != len(tokens):
            return None
        if any(token not in options or len(labels.get(token, [])) != 1 for token in tokens):
            return None
        selected = [labels[token][0].heritage_id for token in tokens]
    def public(entry):
        return UserFavoriteEntry(
            heritage_id=entry.heritage_id, name=entry.name, category=entry.category,
            region=entry.region, image_ref=entry.image_ref, is_public=True,
        )
    by_id = {entry.heritage_id: entry for entry in entries}
    return ([public(by_id[key]) for key in selected],
            [public(entry) for key, entry in by_id.items() if key not in selected])
