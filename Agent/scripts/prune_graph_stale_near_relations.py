"""旧邻近关系清理入口已停用。文化分布参考点不能推导项目距离。"""

from Agent.infrastructure.knowledge_graph.near_relations import plan_prune as plan_prune


def main(argv=None) -> int:
    print("当前图谱不生成 NEAR 关系。请用 sync_heritage_graph 预览并发布专用目录图谱。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
