from fastembed import TextEmbedding

from my_agent.config import settings

INSTRUCTION = "为这个句子生成表示以用于检索相关文章："

def build_embedding_text(payload: dict) -> str:
    """决定哪些 payload 字段参与 embedding。

    默认只嵌入 text（事实文本本身）。时间、召回计数等元信息留在 Payload 里，
    用于过滤和客户端重排——把会变化的 reCallCounter 拼进 embedding 文本，
    每次召回后向量就要重新算一遍，不划算；时间字符串在语义空间里对"最近"
    "上次"这类查询几乎没有贡献。

    如果想做"时间入向量"的 A/B 实验，只改这一个函数即可，下游 upsert 和
    search 会同步生效；但不要在这里拼会变化的字段。
    """
    return payload["text"]

class Embedder:
    def __init__(self):
        self.model = TextEmbedding(model_name=settings.embed_model)

    def embed_passages(self, texts: list[str]):
        return [v.tolist() for v in self.model.embed(texts)]

    def embed_query(self, text: str):
        return next(self.model.embed([INSTRUCTION + text])).tolist()

