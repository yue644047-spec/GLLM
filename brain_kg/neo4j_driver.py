"""Neo4j 驱动封装：连接、约束/索引初始化、读写事务"""
from neo4j import GraphDatabase, basic_auth


class Neo4jDriver:
    def __init__(self, uri, user, password):
        self.driver = GraphDatabase.driver(uri, auth=basic_auth(user, password))
        try:
            self._init_db()
        except Exception:
            # 服务器未启动/暂不可用时静默跳过约束初始化，
            # 由 ping() 上报连接状态，避免构造函数直接抛异常
            pass

    def close(self):
        self.driver.close()

    def ping(self) -> bool:
        """健康检查：验证连接可用"""
        try:
            self.driver.verify_connectivity()
            return True
        except Exception:
            return False

    def _init_db(self):
        """初始化约束和索引（提升性能）"""
        with self.driver.session() as session:
            # 节点ID唯一约束
            session.run("CREATE CONSTRAINT IF NOT EXISTS FOR (n:Entity) REQUIRE n.id IS UNIQUE")
            # 关系权重/日频次/source 索引（source 索引加速按论文过滤关系的查询）
            session.run("CREATE INDEX IF NOT EXISTS FOR ()-[r:RELATES_TO]-() ON (r.weight)")
            session.run("CREATE INDEX IF NOT EXISTS FOR ()-[r:RELATES_TO]-() ON (r.daily_freq)")
            session.run("CREATE INDEX IF NOT EXISTS FOR ()-[r:RELATES_TO]-() ON (r.source)")
            # 论文节点约束 + 标题/摘要全文检索索引（cjk 分析器支持中文）
            session.run("CREATE CONSTRAINT IF NOT EXISTS FOR (n:Paper) REQUIRE n.source IS UNIQUE")
            session.run("""CREATE FULLTEXT INDEX paper_search IF NOT EXISTS
                           FOR (n:Paper) ON EACH [n.title, n.abstract]
                           OPTIONS {indexConfig: {`fulltext.analyzer`: 'cjk'}}""")
            # 数学公式/定理节点：Formula 标签（kind 区分 formula/theorem/lemma/corollary/...）
            # id 格式 "{paper_source}::{original_label}"，唯一且重启安全（MERGE 幂等）
            session.run("CREATE CONSTRAINT IF NOT EXISTS FOR (n:Formula) REQUIRE n.id IS UNIQUE")
            session.run("CREATE INDEX IF NOT EXISTS FOR (n:Formula) ON (n.kind)")
            session.run("CREATE INDEX IF NOT EXISTS FOR (n:Formula) ON (n.source)")
            # 公式间有向关系边按论文 source 过滤加速
            session.run("CREATE INDEX IF NOT EXISTS FOR ()-[r:DERIVES_FROM]-() ON (r.source)")
            session.run("CREATE INDEX IF NOT EXISTS FOR ()-[r:REFERENCES]-() ON (r.source)")

    def write(self, query, **params):
        with self.driver.session() as session:
            result = session.run(query, **params)
            return [record.data() for record in result]

    def read(self, query, **params):
        with self.driver.session() as session:
            result = session.run(query, **params)
            return [record.data() for record in result]
