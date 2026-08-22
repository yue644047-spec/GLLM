"""核心类脑认知图谱（Neo4j 版本）

阶段：
  1. 模式切换 (收敛/发散)
  2. 认知游走 (Cypher 实现)
  3&4. STDP 更新 + 三级偏差门控
  5. 响应生成 (LLM)
  6. 睡眠重放 (离线批量 Cypher)
"""
import random
import time
from collections import deque

import numpy as np

from brain_kg import llm_client
from config import Config


class Neo4jBrainCognitiveGraph:
    def __init__(self, driver):
        self.driver = driver

        # 超参数 (类脑参数)
        self.ltp_rate = Config.LTP_RATE
        self.ltd_rate = Config.LTD_RATE
        self.tau_stdp = Config.TAU_STDP  # 毫秒

        # 稳态门控状态 (内存滑动窗口，避免每次计算全库统计)
        self.weight_history = deque(maxlen=1000)
        self.global_mu = 0.5
        self.global_sigma = 0.15

        # 认知模式
        self.mode = 'CONVERGENT'
        self.llm_temperature = 0.7

        # 重放缓冲区 (存储冻结边/新奇事件，供夜间睡眠处理)
        self.replay_buffer = []

    # ==================== 辅助：全局统计刷新 ====================
    def _update_global_stats_from_db(self):
        """从 Neo4j 拉取全局权重均值和标准差（可定期执行）"""
        query = """
        MATCH ()-[r:RELATES_TO]->()
        RETURN avg(r.weight) AS mu, stdev(r.weight) AS sigma
        """
        result = self.driver.read(query)
        if result and result[0]['mu'] is not None:
            self.global_mu = result[0]['mu']
            sigma = result[0]['sigma']
            self.global_sigma = (sigma if sigma is not None else 0.0) + 1e-8
        # 同时更新内存历史（防止冷启动）
        if len(self.weight_history) == 0:
            self.weight_history.extend([self.global_mu] * 50)

    # ==================== 阶段1: 模式切换 ====================
    def set_cognitive_mode(self, query: str, history_scores: list):
        divergent_keywords = ['如果', '假设', '联想', '创造', '或许', '另类', '打破']
        has_divergent_signal = any(k in query for k in divergent_keywords)
        boring_flag = len(history_scores) >= 3 and all(s < 0.4 for s in history_scores[-3:])

        if has_divergent_signal or boring_flag:
            self.mode = 'DIVERGENT'
            self.llm_temperature = 1.4
        else:
            self.mode = 'CONVERGENT'
            self.llm_temperature = 0.7
        print(f"🧠 [Neo4j] 模式切换: {self.mode}")

    # ==================== 阶段2: 认知游走 (Cypher 实现) ====================
    def cognitive_walk(self, seed_id: str, steps: int = 4) -> list:
        """发散/收敛游走，所有跳转直接在 Neo4j 中完成"""
        if seed_id is None:
            return []

        path = [seed_id]
        current = seed_id

        for _ in range(steps):
            if self.mode == 'CONVERGENT':
                # 收敛：直接 Cypher 取最大权重邻居
                query = """
                MATCH (s:Entity {id: $current})-[r:RELATES_TO]->(t:Entity)
                RETURN t.id AS next_id, r.weight AS weight
                ORDER BY r.weight DESC LIMIT 1
                """
                result = self.driver.read(query, current=current)
                if not result:
                    break
                next_node = result[0]['next_id']
                path.append(next_node)
                current = next_node

            else:  # DIVERGENT
                # 1. 获取所有邻居及其权重
                query = """
                MATCH (s:Entity {id: $current})-[r:RELATES_TO]->(t:Entity)
                RETURN t.id AS next_id, r.weight AS weight
                """
                neighbors = self.driver.read(query, current=current)
                if not neighbors:
                    break

                # 2. 计算与权重成反比的概率 (P ∝ 1/(w+0.05))
                ids = [n['next_id'] for n in neighbors]
                weights = [n['weight'] + 0.05 for n in neighbors]
                inv_weights = [1.0 / w for w in weights]
                probs = np.array(inv_weights) / np.sum(inv_weights)

                # 3. 30% 概率进行二阶跳跃（隔代远亲）
                if random.random() < 0.3:
                    query_2hop = """
                    MATCH (s:Entity {id: $current})-[:RELATES_TO*2..2]->(t:Entity)
                    WHERE NOT (s)-[:RELATES_TO]->(t) AND t.id <> $current
                    RETURN DISTINCT t.id AS next_id
                    LIMIT 10
                    """
                    two_hop = self.driver.read(query_2hop, current=current)
                    if two_hop:
                        next_node = random.choice([t['next_id'] for t in two_hop])
                        path.append(next_node)
                        current = next_node
                        continue

                # 4. 否则按反权重采样
                next_node = np.random.choice(ids, p=probs)
                path.append(next_node)
                current = next_node

        return path

    # ==================== 阶段3 & 4: STDP 更新 + 偏差门控 ====================
    def apply_stdp_with_gating(self, head_id: str, tail_id: str, pre_ts: float, post_ts: float):
        """在 Neo4j 中更新边的权重，同时进行三级偏差门控"""
        dt = (post_ts - pre_ts) / 1000.0  # 转为秒

        # 1. 计算原始 Δw
        if 0 < dt < 0.05:
            delta_w_raw = self.ltp_rate * np.exp(-dt / 0.02)
            p_type = 'LTP'
        elif -0.05 < dt < 0:
            delta_w_raw = -self.ltd_rate * np.exp(dt / 0.02)
            p_type = 'LTD'
        else:
            return  # 超出时间窗

        # 2. 更新内存滑动窗口及全局基线
        self.weight_history.append(delta_w_raw)
        if len(self.weight_history) > 50:
            self.global_mu = float(np.mean(self.weight_history))
            self.global_sigma = float(np.std(self.weight_history)) + 1e-8

        # 3. 偏差门控计算
        z_score = abs(delta_w_raw - self.global_mu) / self.global_sigma
        threshold_1 = 4.0 if self.mode == 'DIVERGENT' else 2.5
        action = 'NORMAL'
        delta_w_final = 0.0

        # 确保头尾节点存在（若不存在则创建）
        self.driver.write("MERGE (a:Entity {id: $h}) MERGE (b:Entity {id: $t})", h=head_id, t=tail_id)

        if z_score < threshold_1:
            delta_w_final = delta_w_raw * 0.9 + 0.1 * self.global_mu
            action = 'PLASTICITY'
            # 边不存在则创建，存在则增量修改
            query = """
            MATCH (a:Entity {id: $h})
            MATCH (b:Entity {id: $t})
            MERGE (a)-[r:RELATES_TO]->(b)
            SET r.weight = coalesce(r.weight, 0.5) + $delta,
                r.daily_freq = coalesce(r.daily_freq, 0) + 1,
                r.last_activated = timestamp()
            RETURN r.weight AS new_weight
            """
            result = self.driver.write(query, h=head_id, t=tail_id, delta=delta_w_final)
            # 权重截断 [0.02, 1.0]
            if result:
                new_w = max(0.02, min(1.0, result[0]['new_weight']))
                self.driver.write(
                    "MATCH (a:Entity {id:$h})-[r:RELATES_TO]->(b:Entity {id:$t}) SET r.weight = $w",
                    h=head_id, t=tail_id, w=new_w)

        elif threshold_1 <= z_score < 3.5:
            delta_w_final = delta_w_raw * 0.5
            action = 'LOCAL_SCALING'
            query = """
            MATCH (a:Entity {id: $h})
            MATCH (b:Entity {id: $t})
            MERGE (a)-[r:RELATES_TO]->(b)
            SET r.weight = coalesce(r.weight, 0.5) + $delta
            RETURN r.weight AS new_weight
            """
            result = self.driver.write(query, h=head_id, t=tail_id, delta=delta_w_final)
            if result:
                new_w = max(0.02, min(1.0, result[0]['new_weight']))
                self.driver.write(
                    "MATCH (a:Entity {id:$h})-[r:RELATES_TO]->(b:Entity {id:$t}) SET r.weight = $w",
                    h=head_id, t=tail_id, w=new_w)
            print(f"⚖️ [Neo4j] 局部稳态介入: {head_id}->{tail_id} 增量压缩至 {delta_w_final:.4f}")

        elif 3.5 <= z_score < 5.0:
            action = 'COGNITIVE_FREEZE'
            self.replay_buffer.append({
                'type': 'FROZEN', 'head': head_id, 'tail': tail_id,
                'delta': float(delta_w_raw), 'z': float(z_score)
            })
            print(f"🧊 [Neo4j] 认知冻结: {head_id}->{tail_id} (z={z_score:.2f})")

        else:  # z >= 5.0
            action = 'STRUCTURAL_NOVELTY'
            new_node_id = f"Novel_{head_id}_{tail_id}_{int(time.time())}"
            # 创建孤立新节点（用 bge-m3 语义向量，与全库 1024 维一致）
            from brain_kg.embedder import embed_text
            rand_emb = embed_text(new_node_id)
            self.driver.write("CREATE (n:Entity {id: $id, embedding: $emb, is_novel: true})",
                              id=new_node_id, emb=rand_emb)
            self.replay_buffer.append({
                'type': 'NOVELTY', 'new_node': new_node_id,
                'source': head_id, 'target': tail_id
            })
            print(f"💥 [Neo4j] 结构新奇: 创建新节点 {new_node_id}")

        return action, delta_w_final

    # ==================== 阶段5: 响应生成 ====================
    def get_path_embeddings(self, path: list):
        """获取路径上所有节点的嵌入，用于 LLM 生成"""
        if not path:
            return []
        query = """
        UNWIND $ids AS id
        MATCH (n:Entity {id: id})
        RETURN n.id AS id, n.embedding AS embedding
        """
        result = self.driver.read(query, ids=path)
        return {r['id']: np.array(r['embedding']) for r in result}

    # ==================== 阶段6: 睡眠重放 (离线批量 Cypher) ====================
    def sleep_replay(self):
        print("\n💤 [Neo4j] 进入慢波睡眠期...")
        summary = {'global_scaled': 0, 'ltp_merged': 0, 'bonus_edges': 0,
                   'synapses_pruned': 0, 'frozen_unfrozen': 0, 'frozen_dropped': 0}

        # 6.1 全局稳态缩放 (保持总权重能量恒定，纯 Cypher 无需 APOC)
        stat_query = "MATCH ()-[r:RELATES_TO]->() RETURN sum(r.weight) AS total, count(r) AS cnt"
        stat = self.driver.read(stat_query)
        if stat and stat[0]['cnt'] > 0:
            total_w = stat[0]['total']
            cnt = stat[0]['cnt']
            target_w = cnt * 0.5  # 期望平均权重为 0.5
            scale_factor = target_w / (total_w + 1e-8)
            # 批量更新所有权重并截断到 [0.02, 1.0]
            result = self.driver.write("""
            MATCH ()-[r:RELATES_TO]->()
            SET r.weight = CASE WHEN r.weight * $scale < 0.02 THEN 0.02
                                WHEN r.weight * $scale > 1.0 THEN 1.0
                                ELSE r.weight * $scale END
            RETURN count(r) AS n
            """, scale=scale_factor)
            summary['global_scaled'] = result[0]['n'] if result else 0
            print(f"📊 [Neo4j] 全局缩放系数: {scale_factor:.3f}")

        # 6.2 晚期 LTP (日频次 >= 5 的边进行语义融合)
        freq_query = """
        MATCH (a:Entity)-[r:RELATES_TO]->(b:Entity)
        WHERE r.daily_freq >= 5 AND a.embedding IS NOT NULL AND b.embedding IS NOT NULL
        RETURN a.id AS h, b.id AS t, a.embedding AS h_emb, b.embedding AS t_emb, r.weight AS w
        LIMIT 100
        """
        freq_edges = self.driver.read(freq_query)
        for edge in freq_edges:
            h_emb = np.array(edge['h_emb'])
            t_emb = np.array(edge['t_emb'])
            merged = (h_emb * 0.6 + t_emb * 0.4)
            new_h = h_emb * 0.9 + merged * 0.1
            new_t = t_emb * 0.9 + merged * 0.1
            # 写回 Neo4j
            self.driver.write("""
            MATCH (a:Entity {id: $h}), (b:Entity {id: $t})
            SET a.embedding = $new_h, b.embedding = $new_t
            """, h=edge['h'], t=edge['t'], new_h=new_h.tolist(), new_t=new_t.tolist())
            print(f"🧬 [Neo4j] 晚期LTP融合: {edge['h']} <-> {edge['t']}")
            summary['ltp_merged'] += 1

        # 6.3 创造力津贴发放 (高评分发散路径)
        creative_items = [item for item in self.replay_buffer if item.get('rating', 0) > 0.8]
        for item in creative_items:
            if 'path' in item:
                for i in range(len(item['path']) - 1):
                    h, t = item['path'][i], item['path'][i + 1]
                    # 给弱连接加津贴 (+0.05)
                    self.driver.write("""
                    MATCH (a:Entity {id:$h})-[r:RELATES_TO]->(b:Entity {id:$t})
                    WHERE r.weight < 0.3
                    SET r.weight = r.weight + 0.05
                    """, h=h, t=t)
                    print(f"🎨 [Neo4j] 创造力津贴: {h}->{t} +0.05")
                    summary['bonus_edges'] += 1

        # 6.4 突触修剪 (遗忘)
        result = self.driver.write("""
        MATCH (a:Entity)-[r:RELATES_TO]->(b:Entity)
        WHERE r.weight < 0.02 AND r.daily_freq = 0
        DELETE r
        RETURN count(r) AS n
        """)
        summary['synapses_pruned'] = result[0]['n'] if result else 0
        print(f"✂️ [Neo4j] 突触修剪完成: {summary['synapses_pruned']} 条")

        # 6.5 冷冻边重放验证 (解冻)
        frozen_items = [item for item in self.replay_buffer if item.get('type') == 'FROZEN']
        for item in frozen_items:
            # 模拟反事实评分 (此处可替换为真实 LLM 调用)
            score = 0.8 if random.random() > 0.3 else 0.4
            if score > 0.7:
                self.driver.write("""
                MATCH (a:Entity {id:$h}), (b:Entity {id:$t})
                MERGE (a)-[r:RELATES_TO]->(b)
                SET r.weight = r.weight + $delta * 0.5
                """, h=item['head'], t=item['tail'], delta=item['delta'])
                print(f"✅ [Neo4j] 冻结边解冻: {item['head']}->{item['tail']}")
                summary['frozen_unfrozen'] += 1
            else:
                print(f"❌ [Neo4j] 冻结边永久丢弃: {item['head']}->{item['tail']}")
                summary['frozen_dropped'] += 1

        # 6.6 重置日频次 & 清空缓冲区
        self.driver.write("MATCH ()-[r:RELATES_TO]->() SET r.daily_freq = 0")
        self.replay_buffer.clear()
        print("🌅 [Neo4j] 睡眠巩固完成！\n")
        return summary

    # ==================== 对外总控 ====================
    def run_interaction(self, user_query: str, seed_entity: str, feedback_score: float = 0.5):
        """单次人机交互总入口"""
        # 确保种子节点存在（新节点用 bge-m3 语义向量，与全库 1024 维一致）
        from brain_kg.embedder import embed_text
        self.driver.write("MERGE (n:Entity {id: $id}) SET n.embedding = coalesce(n.embedding, $emb)",
                          id=seed_entity, emb=embed_text(seed_entity))

        # 1. 模式切换
        self.set_cognitive_mode(user_query, [feedback_score])

        # 2. 认知游走
        path = self.cognitive_walk(seed_entity, steps=4)

        # 3. 沿路径模拟脉冲并执行 STDP (假设时间步长)
        base_ts = time.time()
        for i in range(len(path) - 1):
            pre_ts = base_ts + i * 0.01
            post_ts = pre_ts + 0.02
            self.apply_stdp_with_gating(path[i], path[i + 1], pre_ts, post_ts)

        # 4. 获取路径嵌入 (供 LLM 生成)
        embeddings = self.get_path_embeddings(path)

        # 5. 生成响应 (真实 LLM 或模拟)
        prompt = f"路径: {' -> '.join(path)}\n查询: {user_query}\n模式: {self.mode}"
        response = llm_client.generate_response(prompt, temperature=self.llm_temperature)

        # 6. 将体验存入重放缓冲区 (供夜间发散奖励)
        self.replay_buffer.append({
            'type': 'EXPERIENCE',
            'path': path,
            'query': user_query,
            'rating': feedback_score
        })

        return response, path

    # ==================== 统计查询 (供 API) ====================
    def stats(self) -> dict:
        """节点/边统计（分开查询，避免 MATCH 多模式造成笛卡尔积导致边数虚高）"""
        node_res = self.driver.read("MATCH (n:Entity) RETURN count(n) AS nodes")
        edge_res = self.driver.read(
            "MATCH ()-[r:RELATES_TO]->() RETURN count(r) AS edges, avg(r.weight) AS avg_weight")
        nodes = node_res[0]['nodes'] if node_res else 0
        edges = edge_res[0]['edges'] if edge_res else 0
        avg_weight = edge_res[0]['avg_weight'] if edge_res and edge_res[0]['avg_weight'] is not None else None
        return {
            'nodes': nodes,
            'edges': edges,
            'avg_weight': round(avg_weight, 4) if avg_weight is not None else None,
            'mode': self.mode,
            'llm_temperature': self.llm_temperature,
            'replay_buffer_size': len(self.replay_buffer),
            'llm_configured': bool(Config.LLM_BASE_URL),
        }


# ==================== 运行示例 ====================
if __name__ == "__main__":
    from brain_kg.neo4j_driver import Neo4jDriver

    # 初始化 Neo4j 驱动
    db_driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER, password=Config.NEO4J_PASSWORD)

    # 初始化类脑图谱
    brain_kg = Neo4jBrainCognitiveGraph(db_driver)

    # 预热：从数据库拉取一次全局统计
    brain_kg._update_global_stats_from_db()

    # 模拟日间交互
    print("=== 日间交互 ===")
    resp, path = brain_kg.run_interaction("如果刺激前额叶，能否增强创造力？", "前额叶", feedback_score=0.85)
    print(f"AI: {resp}\n路径: {path}")

    # 手动触发夜间睡眠
    print("\n=== 夜间睡眠 ===")
    brain_kg.sleep_replay()

    # 关闭连接
    brain_kg.close()
