import os
import re
import time
import uuid
from collections import deque
from pathlib import Path

import fitz
import tiktoken
from docx import Document
from dotenv import load_dotenv
from google import genai
from google.genai import types
from qdrant_client import QdrantClient, models

# ============================================================
# SENTINEL RAG PIPELINE
# Persistent local Qdrant + Gemini Embedding 2
# Supports resumable ingestion and preserves existing points.
# ============================================================

load_dotenv()

# ---------------- CONFIGURATION ----------------

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data" / "raw"
RESULTS_DIR = BASE_DIR / "results"
QDRANT_PATH = BASE_DIR / "qdrant_storage"

COLLECTION = "sentinel_documents"

VECTOR_SIZE = 3072
CHUNK_SIZE = 800
CHUNK_OVERLAP = 100

# Conservative batch/rate settings for Gemini free tier.
BATCH_SIZE = 8
TOKEN_LIMIT_PER_MINUTE = 24000
TOKEN_WINDOW_SECONDS = 60

EMBEDDING_MODEL = "gemini-embedding-2"
SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".txt", ".md"}

# ---------------- CLIENT CONNECTIONS ----------------

api_key = os.getenv("GEMINI_API_KEY")
if not api_key:
    raise RuntimeError(
        "GEMINI_API_KEY was not found. Add it to your .env file."
    )

gemini = genai.Client(api_key=api_key)

# Local persistent Qdrant. No Qdrant Cloud URL or API key required.
qdrant = QdrantClient(path=str(QDRANT_PATH))

tokenizer = tiktoken.get_encoding("cl100k_base")


# ---------------- DOCUMENT READING ----------------

def read_document(path: Path) -> str:
    suffix = path.suffix.lower()

    if suffix == ".pdf":
        with fitz.open(path) as doc:
            return "\n".join(page.get_text() for page in doc)

    if suffix == ".docx":
        doc = Document(path)
        paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
        return "\n".join(paragraphs)

    if suffix in {".txt", ".md"}:
        return path.read_text(encoding="utf-8", errors="ignore")

    return ""


def clean_text(text: str) -> str:
    text = text.replace("\x00", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------------- TOKEN-BASED CHUNKING ----------------

def split_into_chunks(text: str) -> list[str]:
    tokens = tokenizer.encode(text)
    chunks = []
    start = 0

    while start < len(tokens):
        end = min(start + CHUNK_SIZE, len(tokens))
        chunk = tokenizer.decode(tokens[start:end]).strip()

        if chunk:
            chunks.append(chunk)

        if end >= len(tokens):
            break

        start = end - CHUNK_OVERLAP

    return chunks


# ---------------- DOCUMENT TYPE ----------------

def get_document_type(path: Path) -> str:
    parts = [part.lower() for part in path.parts]

    categories = [
        "rbi",
        "npci",
        "playbooks",
        "investigator_notes",
        "chargeback_narratives",
    ]

    for category in categories:
        if category in parts:
            return category

    return "other"


# ---------------- LOAD AND CHUNK DOCUMENTS ----------------

def load_documents() -> list[dict]:
    if not DATA_DIR.exists():
        raise FileNotFoundError(
            f"Document folder does not exist: {DATA_DIR}"
        )

    files = [
        path for path in DATA_DIR.rglob("*")
        if path.is_file()
        and path.suffix.lower() in SUPPORTED_EXTENSIONS
    ]

    if len(files) < 200:
        raise ValueError(
            f"Only {len(files)} supported source documents found. "
            "The assignment requires at least 200."
        )

    records = []

    for index, path in enumerate(files, start=1):
        try:
            raw_text = read_document(path)
            text = clean_text(raw_text)

            if not text:
                print(f"Skipping empty/unreadable document: {path.name}")
                continue

            chunks = split_into_chunks(text)

            for chunk_number, chunk in enumerate(chunks):
                records.append({
                    "text": chunk,
                    # Keep basename to match the first 96 points
                    # uploaded by the earlier version of the script.
                    "source_document": path.name,
                    "document_type": get_document_type(path),
                    "chunk_number": chunk_number,
                })

            if index % 100 == 0:
                print(f"Read {index}/{len(files)} source documents")

        except Exception as error:
            print(f"Could not process {path}: {error}")

    print("\nDOCUMENT PROCESSING SUMMARY")
    print("Source documents discovered:", len(files))
    print("Non-empty chunks created:", len(records))

    return records


# ---------------- GEMINI EMBEDDINGS ----------------

def generate_embeddings(texts: list[str]) -> list[list[float]]:
    response = gemini.models.embed_content(
        model=EMBEDDING_MODEL,
        contents=texts,
        config=types.EmbedContentConfig(
            output_dimensionality=VECTOR_SIZE
        ),
    )

    if not response.embeddings:
        raise RuntimeError("Gemini returned no embeddings.")

    vectors = [item.values for item in response.embeddings]

    if len(vectors) != len(texts):
        raise RuntimeError(
            f"Expected {len(texts)} embeddings, received {len(vectors)}."
        )

    for vector in vectors:
        if len(vector) != VECTOR_SIZE:
            raise ValueError(
                f"Expected {VECTOR_SIZE} dimensions, got {len(vector)}."
            )

    return vectors


# ---------------- QDRANT HEALTH CHECK ----------------

def health_check() -> None:
    collections = qdrant.get_collections()
    print("Qdrant connection successful!")
    print("Existing collections:", collections)


# ---------------- CREATE COLLECTION WITHOUT DELETING ----------------

def create_collection() -> None:
    existing = [
        collection.name
        for collection in qdrant.get_collections().collections
    ]

    if COLLECTION not in existing:
        qdrant.create_collection(
            collection_name=COLLECTION,
            vectors_config=models.VectorParams(
                size=VECTOR_SIZE,
                distance=models.Distance.COSINE,
            ),
        )
        print("Collection created:", COLLECTION)
    else:
        print("Existing collection preserved:", COLLECTION)

    count = qdrant.count(
        collection_name=COLLECTION,
        exact=True,
    ).count

    print("Existing points:", count)


# ---------------- RESUMABLE INGESTION ----------------

def make_point_id(record: dict) -> str:
    # Deterministic IDs prevent duplicate points on reruns.
    identity = (
        f"{record['document_type']}/"
        f"{record['source_document']}/"
        f"{record['chunk_number']}"
    )
    return str(uuid.uuid5(uuid.NAMESPACE_URL, identity))


def load_existing_chunk_keys() -> set[tuple]:
    """
    Read existing payload keys from Qdrant.
    This also recognizes the first 96 points created by the
    previous script, which used random UUIDs.
    """
    existing_keys = set()
    offset = None

    while True:
        points, offset = qdrant.scroll(
            collection_name=COLLECTION,
            limit=500,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )

        for point in points:
            payload = point.payload or {}
            source = payload.get("source_document")
            doc_type = payload.get("document_type")
            chunk_number = payload.get("chunk_number")

            if (
                source is not None
                and doc_type is not None
                and chunk_number is not None
            ):
                existing_keys.add(
                    (doc_type, source, chunk_number)
                )

        if offset is None:
            break

    return existing_keys


def wait_for_token_capacity(
    recent_batches: deque,
    estimated_tokens: int,
) -> None:
    # A single batch should fit within the configured budget.
    if estimated_tokens > TOKEN_LIMIT_PER_MINUTE:
        raise ValueError(
            "One embedding batch exceeds the configured token budget. "
            "Reduce BATCH_SIZE."
        )

    while True:
        now = time.monotonic()

        while (
            recent_batches
            and now - recent_batches[0][0] >= TOKEN_WINDOW_SECONDS
        ):
            recent_batches.popleft()

        used_tokens = sum(item[1] for item in recent_batches)

        if used_tokens + estimated_tokens <= TOKEN_LIMIT_PER_MINUTE:
            return

        if recent_batches:
            wait_seconds = max(
                1,
                TOKEN_WINDOW_SECONDS
                - (now - recent_batches[0][0])
                + 1,
            )
        else:
            wait_seconds = 5

        print(
            f"Rate limiter: waiting {wait_seconds:.0f} seconds "
            "before the next embedding batch..."
        )
        time.sleep(wait_seconds)


def embed_with_retry(texts: list[str]) -> list[list[float]]:
    max_attempts = 6

    for attempt in range(1, max_attempts + 1):
        try:
            return generate_embeddings(texts)

        except Exception as error:
            message = str(error)
            is_rate_limit = (
                "429" in message
                or "RESOURCE_EXHAUSTED" in message
            )

            if not is_rate_limit or attempt == max_attempts:
                raise

            # Conservative wait. The API may ask for a shorter or
            # longer retry delay; this avoids immediately retrying.
            wait_seconds = min(180, 45 * attempt)

            print(
                f"Gemini rate limit (attempt {attempt}/{max_attempts}). "
                f"Waiting {wait_seconds} seconds before retry..."
            )
            time.sleep(wait_seconds)

    raise RuntimeError("Embedding retries exhausted.")


def ingest_records(records: list[dict]) -> None:
    recent_batches = deque()

    # Load existing keys once. This preserves the earlier random-ID
    # points and makes subsequent runs resumable.
    existing_keys = load_existing_chunk_keys()

    print("Existing document chunks detected:", len(existing_keys))

    newly_uploaded = 0
    skipped = 0

    for start in range(0, len(records), BATCH_SIZE):
        batch = records[start:start + BATCH_SIZE]
        missing = []

        for record in batch:
            key = (
                record["document_type"],
                record["source_document"],
                record["chunk_number"],
            )

            if key in existing_keys:
                skipped += 1
            else:
                missing.append((record, make_point_id(record)))

        if not missing:
            print(
                f"Batch {start + 1}-{start + len(batch)}: "
                "already uploaded; skipped."
            )
            continue

        texts = [record["text"] for record, _ in missing]

        # cl100k_base is an estimate, not Gemini's exact tokenizer.
        estimated_tokens = sum(
            len(tokenizer.encode(text)) for text in texts
        )

        wait_for_token_capacity(
            recent_batches,
            estimated_tokens,
        )

        vectors = embed_with_retry(texts)

        # Record estimated usage after successful embedding.
        recent_batches.append(
            (time.monotonic(), estimated_tokens)
        )

        points = []

        for (record, point_id), vector in zip(missing, vectors):
            points.append(
                models.PointStruct(
                    id=point_id,
                    vector=vector,
                    payload={
                        "text": record["text"],
                        "source_document": record["source_document"],
                        "document_type": record["document_type"],
                        "chunk_number": record["chunk_number"],
                    },
                )
            )

        qdrant.upsert(
            collection_name=COLLECTION,
            points=points,
            wait=True,
        )

        # Update in-memory keys only after successful Qdrant upsert.
        for record, _ in missing:
            existing_keys.add((
                record["document_type"],
                record["source_document"],
                record["chunk_number"],
            ))

        newly_uploaded += len(points)

        total_points = qdrant.count(
            collection_name=COLLECTION,
            exact=True,
        ).count

        print(
            f"Newly uploaded this run: {newly_uploaded} | "
            f"Skipped: {skipped} | "
            f"Total in Qdrant: {total_points}/{len(records)}"
        )

    final_count = qdrant.count(
        collection_name=COLLECTION,
        exact=True,
    ).count

    print("\nINGESTION SUMMARY")
    print("Newly uploaded this run:", newly_uploaded)
    print("Already present/skipped:", skipped)
    print("Total points in Qdrant:", final_count)


# ---------------- SEMANTIC SEARCH ----------------

def search_documents(
    query: str,
    limit: int = 5,
    doc_type: str | None = None,
):
    query_vector = generate_embeddings([query])[0]

    search_filter = None

    if doc_type:
        search_filter = models.Filter(
            must=[
                models.FieldCondition(
                    key="document_type",
                    match=models.MatchValue(value=doc_type),
                )
            ]
        )

    response = qdrant.query_points(
        collection_name=COLLECTION,
        query=query_vector,
        query_filter=search_filter,
        limit=limit,
        with_payload=True,
    )

    return response.points


# ---------------- TEN NATURAL-LANGUAGE QUERIES ----------------

QUERIES = [
    "What should an investigator check when a new device makes a large payment?",
    "How can transaction velocity indicate possible UPI fraud?",
    "What are the warning signs of account takeover?",
    "How should a suspicious high-value transaction be investigated?",
    "What factors indicate a risky merchant category code?",
    "How can multiple customers using the same device indicate fraud?",
    "What should happen when a transaction is made from an unusual location?",
    "How should chargeback evidence be evaluated?",
    "What are the indicators of suspicious transaction patterns at night?",
    "When should a transaction be allowed, reviewed or blocked?",
]


def run_searches() -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    output = []

    for number, query in enumerate(QUERIES, start=1):
        print("\n" + "=" * 75)
        print(f"SEARCH {number}: {query}")
        print("=" * 75)

        hits = search_documents(query, limit=5)
        output.append(f"\nSEARCH {number}: {query}\n")

        for rank, hit in enumerate(hits, start=1):
            payload = hit.payload or {}

            result = (
                f"\nRank: {rank}"
                f"\nScore: {hit.score:.4f}"
                f"\nSource: {payload.get('source_document')}"
                f"\nType: {payload.get('document_type')}"
                f"\nChunk: {payload.get('chunk_number')}"
                f"\nText: {payload.get('text', '')[:500]}"
            )

            print(result)
            output.append(result)

    result_file = RESULTS_DIR / "search_results.txt"
    result_file.write_text("\n".join(output), encoding="utf-8")
    print("\nSearch results saved to:", result_file)


# ---------------- PAYLOAD FILTER SEARCH ----------------

def filtered_search() -> None:
    query = (
        "What should an investigator check when a new device "
        "makes a large payment?"
    )

    print("\nFILTERED SEARCH: RBI documents only")

    hits = search_documents(
        query,
        limit=5,
        doc_type="rbi",
    )

    for rank, hit in enumerate(hits, start=1):
        payload = hit.payload or {}

        print(
            f"\nRank: {rank}"
            f"\nScore: {hit.score:.4f}"
            f"\nSource: {payload.get('source_document')}"
            f"\nType: {payload.get('document_type')}"
            f"\nChunk: {payload.get('chunk_number')}"
            f"\nText: {payload.get('text', '')[:500]}"
        )


# ---------------- MAIN ----------------

def main() -> None:
    try:
        health_check()

        records = load_documents()
        if not records:
            raise RuntimeError("No readable document chunks were found.")

        create_collection()
        ingest_records(records)

        final_count = qdrant.count(
            collection_name=COLLECTION,
            exact=True,
        ).count

        print("\nFinal Qdrant point count:", final_count)

        run_searches()
        filtered_search()

        print("\nSENTINEL RAG PIPELINE COMPLETED!")

    finally:
        qdrant.close()


if __name__ == "__main__":
    main()
