from threading import Lock


class EmbeddingService:
    MODEL_NAME = "BAAI/bge-small-en-v1.5"

    def __init__(self):
        self._model = None
        self._load_lock = Lock()

    @property
    def model(self):
        # Health checks, lexical search and definition lookups do not need
        # PyTorch or a model download. Share one load across concurrent calls.
        with self._load_lock:
            if self._model is None:
                from sentence_transformers import SentenceTransformer

                self._model = SentenceTransformer(self.MODEL_NAME)
            return self._model

    def embed(
        self,
        text: str,
    ) -> list[float]:
        vector = self.model.encode(
            text,
            normalize_embeddings=True,
        )

        return vector.tolist()

    def embed_many(
        self,
        texts: list[str],
    ) -> list[list[float]]:
        if not texts:
            return []

        vectors = self.model.encode(
            texts,
            normalize_embeddings=True,
        )

        return vectors.tolist()