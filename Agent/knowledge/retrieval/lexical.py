"""Deterministic lexical recall for short Chinese and Latin knowledge queries."""
from collections import Counter
import math
import re


#: 检索短语中的泛化描述词/问句词：作为分隔符切分，而不是在名称内部按子串删除，
#: 避免“传承人”退化成“人”、“文化馆”退化成“馆”或制造跨缺口的噪音 bigram。
#: 泛化词表只收类别/级别/节庆/问句等功能词，不收任何具体项目词。
_QUERY_STOPWORDS = tuple(sorted({
    "历史", "技艺", "特色", "工艺", "特点", "文化", "传统", "非遗", "介绍",
    "区别", "什么", "怎么", "如何", "有哪些", "哪些", "是谁", "哪个", "哪里",
    "内容", "资料", "信息", "情况", "详情", "分布", "传承人", "传承", "包括",
    "以及", "主要", "可以", "是否", "有没有", "一下", "说说", "讲讲", "请问",
    "详细", "具体", "相关", "方面", "知识", "了解", "知道", "看看", "给我",
    "帮我", "代表剧目", "代表作品", "艺术特色", "表演特点", "文化背景",
    "地域关联", "体验建议", "保护单位", "申报地区", "分布地区", "表演形式",
    "历史渊源", "传承情况", "传承现状", "项目级别", "体验活动", "旅游攻略",
    "流派", "唱腔", "伴奏", "乐器", "剧目", "表演",
    # 类别/领域泛化词（含常见复合词；避免“传统戏剧项目”被当成主体）
    "传统音乐", "传统戏剧", "传统美术", "传统技艺", "传统舞蹈", "传统工艺",
    "传统戏曲", "民间音乐", "民间美术", "民间舞蹈", "民间文学", "手工技艺",
    "地方戏曲", "曲艺", "板式", "行当", "声腔", "曲牌",
    "非物质文化遗产", "文化遗产", "民俗", "讲究", "材料",
    # 级别词与泛化问句/节庆/指代类功能词
    "国家级", "省级", "市级", "区级", "县级", "为什么", "又称", "俗称",
    "简称", "原名", "民间", "项目", "类似", "代表", "期间", "几种", "多少",
    "端午节", "春节", "元宵节", "清明节", "中秋节", "七夕",
}, key=lambda word: (-len(word), word)))
#: 单字连接/虚词：只在两侧都有内容（>=2 字）或句尾时作为分隔，保留“和县/太和山/和平区”
#: 这类名称内部字。
_SINGLE_DELIMITERS = frozenset("的了与和及或跟有是在吗呢吧啊呀")
_TRAILING_PARTICLES = frozenset("的了吗呢吧啊呀有是在")
_EDGE_TRIM = re.compile(
    r"^(?:的|了|吗|呢|吧|啊|呀)+|(?:的|了|吗|呢|吧|啊|呀|有|是|在)+$")
_SPLIT = re.compile(r"[\s，。！？、,.!?：:；;（）()\[\]【】]+")


def terms(text):
    tokens = []
    for word in re.findall(r"[a-z0-9]+|[\u3400-\u9fff\U00020000-\U0003134f]+", text.lower()):
        if word.isascii() or len(word) == 1:
            tokens.append(word)
        else:
            tokens.extend(word[i:i + 2] for i in range(len(word) - 1))
    return frozenset(tokens)


def _split_fragments(part: str) -> list[str]:
    """按泛化词/问句词和受保护的单字连接词切出主体片段（不跨片段造 bigram）。"""
    fragments: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        text = _EDGE_TRIM.sub("", "".join(buffer).strip())
        buffer.clear()
        if len(text) >= 2 or (text.isascii() and text):
            fragments.append(text)

    i, size = 0, len(part)
    while i < size:
        matched = next((word for word in _QUERY_STOPWORDS if part.startswith(word, i)), None)
        if matched is not None:
            flush()
            i += len(matched)
            continue
        char = part[i]
        if char in _SINGLE_DELIMITERS:
            rest = size - (i + 1)
            if not buffer and rest == 0:
                i += 1
                continue
            if buffer and rest >= 2 and len("".join(buffer).strip()) >= 2:
                flush()
                i += 1
                continue
            if buffer and rest == 0 and char in _TRAILING_PARTICLES:
                flush()
                i += 1
                continue
        buffer.append(char)
        i += 1
    flush()
    return fragments


def _merge_short_cjk(fragments: list[str]) -> list[str]:
    """把被空白/“的”拆开的短中文片段拼回一个主体（如“陕北 说书/陕北的说书”）。

    只合并两侧都短于 3 字且合起来不超过 6 字的纯中文片段，避免把
    “安塞腰鼓 陕北说书”两个完整项目名误并成一个。
    """
    merged: list[str] = []
    for fragment in fragments:
        if (merged and len(fragment) < 3 and len(merged[-1]) < 3
                and re.fullmatch(r"[\u3400-\u9fff]+", fragment)
                and re.fullmatch(r"[\u3400-\u9fff]+", merged[-1])
                and len(merged[-1]) + len(fragment) <= 6):
            merged[-1] += fragment
        else:
            merged.append(fragment)
    return merged


def subject_fragments(text):
    """查询主体片段（保留片段边界）：用于检查完整主体名是否被同一文档覆盖。"""
    fragments = []
    raw = str(text or "").lower()
    for part in _SPLIT.split(raw):
        if not part:
            continue
        for fragment in _merge_short_cjk(_split_fragments(part)):
            words = terms(fragment)
            if words:
                fragments.append((fragment, words))
    return tuple(fragments)


def subject_terms(text):
    """查询主体词：按空白/标点及泛化词切分主体片段，只在片段内部取中文 bigram。"""
    wanted = set()
    for _fragment, words in subject_fragments(text):
        wanted.update(words)
    return frozenset(wanted)


_FOLLOWUP_REFERENCE = re.compile(
    r"(?:它|(?<!其)[他她]|(?<!尤)其(?!他)|(?<!应)该|这个|那个|这些|那些|前者|后者|上述|上面|前面|继续|还有)")


def starts_new_topic(question: str) -> bool:
    """仅把独立的告别旧话题分句当作边界，避免把“这个”误作新问题的检索主体。"""
    opening = _SPLIT.split(question.strip(), maxsplit=1)[0]
    opening = opening.removeprefix("我们").removeprefix("我").removesuffix("了")
    return bool(re.fullmatch(
        r"先?[不别][聊说谈讲提问](?:这个|那个|这些|它)"
        r"|(?:这个|那个|这些|它)先?(?:不[聊说谈]|放一放|放下)"
        r"|换一?个话题", opening,
    ))


def needs_context(question: str) -> bool:
    """按首个问句判断是否承接上文，后续问句的代词可指向本轮刚引入的对象。"""
    if starts_new_topic(question):
        return False
    first = re.split(r"[？?]", question, maxsplit=1)[0]
    return bool(_FOLLOWUP_REFERENCE.search(first)) or not subject_terms(first)


def _is_cjk(char: str) -> bool:
    return "\u3400" <= char <= "\u9fff" or "\U00020000" <= char <= "\U0003134f"


def _cjk_fragment(fragment: str) -> bool:
    return any(_is_cjk(char) for char in fragment)


def primary_subject_fragments(text) -> tuple[str, ...]:
    """3 字以上中文主体片段：用于判断语料是否覆盖完整主体名。"""
    fragments = []
    for fragment, _words in subject_fragments(text):
        # 单字连接词可能被切到片段开头（如“秦腔的历史和流派”切成“和流派”）：
        # 仅去掉开头连接字后再判断，保留“和县/和平区”等名称内部字。
        stripped = fragment.lstrip("与和及或跟")
        if len(stripped) >= 3 and _cjk_fragment(stripped):
            fragments.append(stripped)
    return tuple(fragments)


def _fragment_covered(fragment: str, document_text: str) -> bool:
    """判断文档是否真正覆盖查询主体名。

    - 短主体（≤6 字）：要求至少 80% 长度的连续子串出现（如“陕北说书”要求
      完整 4 字，不能只靠“陕北说唱”或分散的“陕北/说书”命中；“看安塞腰鼓”
      仍可命中“安塞腰鼓”）。
    - 长描述性查询（>6 字）：要求至少两个不同的 3 字连续片段出现，避免
      “九连环制作技艺”仅因文档提到“九连环”就被当成在讲该项目。
    """
    text = str(document_text or "").lower()
    fragment = str(fragment or "").lower()
    if len(fragment) <= 6:
        threshold = max(3, math.ceil(len(fragment) * 0.8))
        return any(fragment[index:index + threshold] in text
                   for index in range(len(fragment) - threshold + 1))
    grams = {
        fragment[index:index + 3]
        for index in range(len(fragment) - 2)
        if all(_is_cjk(char) for char in fragment[index:index + 3])
    }
    if not grams:
        return fragment in text
    return sum(1 for gram in grams if gram in text) >= 2


class LexicalCorpus:
    """Pre-tokenized chunks for a published collection and one visibility scope."""

    def __init__(self, chunks, allowed_scopes):
        self.rows = [
            (chunk, terms(chunk.content + " " + str(chunk.metadata.get("title", ""))))
            for chunk in chunks if chunk.metadata.get("scope") in allowed_scopes
        ]

    def bound_chunks(self, project_ids, doc_ids):
        return [chunk for chunk, _ in self.rows
                if chunk.doc_id in doc_ids or chunk.metadata.get("heritage_id") in project_ids]

    def search(self, query, top_k):
        return _search(self.rows, query, top_k)


def lexical_hits(chunks, query, top_k, allowed_scopes):
    return LexicalCorpus(chunks, allowed_scopes).search(query, top_k)


def _search(candidates, query, top_k):
    from Agent.knowledge.indexes.vector_index import ChunkHit

    wanted = subject_terms(query)
    if not wanted or not candidates:
        return []
    frequency = Counter(term for _, words in candidates for term in words & wanted)
    present = {term for term in wanted if frequency[term] > 0}
    if not present:
        return []
    if len(wanted) >= 2 and len(present) < 2:
        # 查询主体由多个词面组成，却只撞到语料里一个泛化词面（如问“咸阳
        # 茯茶”只剩“咸阳”、“西秦刺绣”只剩“刺绣”）：不足以证明文档在讲
        # 该主体，按未命中处理，避免把无关项目当证据。
        return []
    primary = primary_subject_fragments(query)
    doc_words = {}
    doc_texts = {}
    for chunk, words in candidates:
        doc_id = getattr(chunk, "doc_id", None) or chunk.chunk_id
        doc_words.setdefault(doc_id, set()).update(words & present)
        text = (chunk.content + " " + str(chunk.metadata.get("title", ""))).lower()
        doc_texts[doc_id] = doc_texts.get(doc_id, "") + " " + text
    weights = {term: math.log(1 + (len(candidates) + 0.5) / (frequency[term] + 0.5))
               for term in present}
    total = sum(weights.values())
    if primary:
        covered_docs = {
            doc_id for doc_id, text in doc_texts.items()
            if any(_fragment_covered(fragment, text) for fragment in primary)
        }
        eligible_docs = covered_docs & set(doc_words)
        if not eligible_docs:
            return []
    else:
        # 查询主体里最关键的（IDF 最高）1-2 个词必须在同一文档的检索范围中出现；
        # 防止文档只撞到“凤翔”“历史”等单个词面或泛化词就被当作命中。
        ranked = sorted(present, key=lambda term: (-weights[term], term))
        required = set(ranked[:2])
        eligible_docs = {doc_id for doc_id, words in doc_words.items() if required <= words}
        if not eligible_docs:
            return []
    hits = []
    for chunk, words in candidates:
        doc_id = getattr(chunk, "doc_id", None) or chunk.chunk_id
        if doc_id not in eligible_docs:
            continue
        matched = words & present
        if not matched:
            continue
        if primary:
            # 有完整主体名时，chunk 自身也要包含主体名片段，避免同文档无关片段。
            chunk_text = (chunk.content + " "
                          + str(chunk.metadata.get("title", ""))).lower()
            if not any(_fragment_covered(fragment, chunk_text) for fragment in primary):
                continue
        elif not (matched & required):
            continue
        hits.append(ChunkHit(chunk, sum(weights[term] for term in matched) / total))
    return sorted(hits, key=lambda hit: (-hit.score, hit.chunk.chunk_id))[:top_k]
