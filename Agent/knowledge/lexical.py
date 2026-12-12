"""Deterministic lexical recall for short Chinese and Latin knowledge queries."""
from collections import Counter
import math
import re


def terms(text):
    tokens = []
    for word in re.findall(r"[a-z0-9]+|[\u3400-\u9fff\U00020000-\U0003134f]+", text.lower()):
        if word.isascii() or len(word) == 1:
            tokens.append(word)
        else:
            tokens.extend(word[i:i + 2] for i in range(len(word) - 1))
    return frozenset(tokens)


def lexical_hits(chunks, query, top_k, allowed_scopes):
    from .vector_index import ChunkHit

    candidates = [(chunk, terms(chunk.content + " " + str(chunk.metadata.get("title", ""))))
                  for chunk in chunks if chunk.metadata.get("scope") in allowed_scopes]
    wanted = terms(query)
    if not wanted or not candidates:
        return []
    frequency = Counter(term for _, words in candidates for term in words & wanted)
    weights = {term: math.log(1 + (len(candidates) + 0.5) / (frequency[term] + 0.5))
               for term in wanted}
    total = sum(weights.values())
    hits = [ChunkHit(chunk, sum(weights[term] for term in words & wanted) / total)
            for chunk, words in candidates if words & wanted]
    return sorted(hits, key=lambda hit: (-hit.score, hit.chunk.chunk_id))[:top_k]
