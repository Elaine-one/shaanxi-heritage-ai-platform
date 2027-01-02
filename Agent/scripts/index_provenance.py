# -*- coding: utf-8 -*-
"""只读输出某个已发布 Chroma collection 的索引溯源 JSON。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from Agent.knowledge.indexes.chroma_index import ChromaVectorIndex
from Agent.knowledge.indexes.index_provenance import build_index_provenance


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读索引溯源")
    parser.add_argument("--persist-dir", required=True)
    parser.add_argument("--collection", required=True)
    parser.add_argument("--model-path", default=None)
    parser.add_argument("--dimension", type=int, default=None)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    index = ChromaVectorIndex(persist_dir=args.persist_dir, collection=args.collection)
    provenance = build_index_provenance(
        index, model_path=args.model_path, dimension=args.dimension)
    payload = provenance.as_dict()
    output = Path(args.output).expanduser().resolve()
    if output == Path(args.persist_dir).expanduser().resolve() or output.is_relative_to(
            Path(args.persist_dir).expanduser().resolve()):
        raise SystemExit("输出文件不得写入索引目录")
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=1,
                                 sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
