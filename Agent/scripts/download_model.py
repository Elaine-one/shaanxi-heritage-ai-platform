#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
嵌入模型下载脚本
用于下载嵌入模型到本地，避免每次启动时从网络下载
"""

from pathlib import Path
from loguru import logger


def download_model(model_name: str = "BAAI/bge-small-zh", save_dir: str = None):
    """
    下载嵌入模型到本地
    
    Args:
        model_name: 模型名称
        save_dir: 保存目录
    """
    from sentence_transformers import SentenceTransformer
    
    if save_dir is None:
        save_dir = Path(__file__).parent.parent / "data" / "models" / model_name.split("/")[-1]
    else:
        save_dir = Path(save_dir)
    
    save_dir.mkdir(parents=True, exist_ok=True)
    
    logger.info(f"正在下载模型: {model_name}")
    logger.info(f"保存目录: {save_dir}")
    
    try:
        model = SentenceTransformer(model_name)
        model.save(str(save_dir))
        logger.info(f"模型下载完成: {save_dir}")
        return str(save_dir)
    except Exception as e:
        logger.error(f"模型下载失败: {e}")
        raise


if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(description="下载嵌入模型")
    parser.add_argument("--model", default="BAAI/bge-small-zh", help="模型名称")
    parser.add_argument("--save-dir", default=None,
                        help="保存目录；缺省为 Agent/data/models/<模型名末段>")
    
    args = parser.parse_args()
    
    download_model(args.model, args.save_dir)
