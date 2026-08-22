# -*- coding: utf-8 -*-
"""图谱统计辅助（供注入管线打印注入前后统计）。

注意：本仓库不含类脑认知引擎（Neo4jBrainCognitiveGraph / STDP / 认知游走 /
睡眠重放等），该模块仅提供公开的图统计查询能力。
"""


class GraphStats:
    def __init__(self, driver):
        self.driver = driver

    def _update_global_stats_from_db(self):
        """兼容旧调用（无内存状态，空实现）"""
        return None

    def stats(self) -> dict:
        node_res = self.driver.read("MATCH (n:Entity) RETURN count(n) AS nodes")
        edge_res = self.driver.read(
            "MATCH ()-[r:RELATES_TO]->() RETURN count(r) AS edges, avg(r.weight) AS avg_weight")
        nodes = node_res[0]["nodes"] if node_res else 0
        edges = edge_res[0]["edges"] if edge_res else 0
        avg_weight = (edge_res[0]["avg_weight"]
                      if edge_res and edge_res[0]["avg_weight"] is not None else None)
        return {
            "nodes": nodes,
            "edges": edges,
            "avg_weight": round(avg_weight, 4) if avg_weight is not None else None,
        }
