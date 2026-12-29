from fastembed import TextEmbedding

from my_agent.config import settings

INSTRUCTION = "为这个句子生成表示以用于检索相关文章："


class Embedder:
    def __init__(self):
        self.model = TextEmbedding(model_name=settings.embed_model)

    def embed_passages(self, texts: list[str]):
        return [v.tolist() for v in self.model.embed(texts)]

    def embed_query(self, text: str):
        return next(self.model.embed([INSTRUCTION + text])).tolist()

