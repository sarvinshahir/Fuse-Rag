"""Turning a search query into a vector."""
import clients
import settings


def embed_query(text):
    response = clients.get_openai().embeddings.create(
        input=text,
        model=settings.EMBEDDING_MODEL
    )
    return response.data[0].embedding
