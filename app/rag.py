import os
import re
from pathlib import Path
from typing import Any
import chromadb


class PolicyRAG:
    """Indexes HR/IT policy markdown files into ChromaDB and retrieves relevant chunks with sources."""

    def __init__(self, persist_dir: str | None = None, docs_dir: str | None = None):
        self.persist_dir = persist_dir or os.getenv("CHROMA_PERSIST_DIR", "./data/chroma")
        self.docs_dir = Path(docs_dir or os.getenv("POLICY_DOCS_DIR", "./data/policies"))
        Path(self.persist_dir).mkdir(parents=True, exist_ok=True)
        self.client = chromadb.PersistentClient(path=self.persist_dir)
        self.collection = self.client.get_or_create_collection(
            name="hr_it_policies",
            metadata={"hnsw:space": "cosine"},
        )
        if self.collection.count() == 0:
            self.index_policies()

    def _chunk_markdown(self, md_file: Path) -> list[tuple[str, str, dict[str, Any]]]:
        """Split a markdown file into meaningful section chunks with document title context."""
        raw = md_file.read_text(encoding="utf-8").strip()
        if not raw:
            return []

        lines = raw.splitlines()
        doc_title = md_file.stem.replace("_", " ").title()
        for line in lines:
            if line.startswith("# "):
                doc_title = line.lstrip("# ").strip()
                break

        # Split by level-2 headings while avoiding empty title-only chunks
        parts = re.split(r"\n(?=##\s+)", raw)
        chunks: list[tuple[str, str, dict[str, Any]]] = []
        idx = 0
        for part in parts:
            text = part.strip()
            if not text:
                continue
            # Skip standalone H1 header-only block when section blocks follow
            if text.startswith("# ") and "\n" not in text and len(parts) > 1:
                continue
            first_line = text.splitlines()[0].lstrip("# ").strip()
            enriched = text if text.startswith(f"# {doc_title}") else f"# {doc_title}\n\n{text}"
            chunks.append(
                (
                    f"{md_file.name}::{idx}",
                    enriched,
                    {
                        "source": md_file.name,
                        "doc_title": doc_title,
                        "section": first_line,
                    },
                )
            )
            idx += 1
        return chunks

    def index_policies(self, reset: bool = False) -> dict[str, Any]:
        """Chunk markdown policy files and upsert them into ChromaDB."""
        if not self.docs_dir.exists():
            return {"indexed_files": 0, "indexed_chunks": 0, "files": []}

        if reset:
            try:
                self.client.delete_collection("hr_it_policies")
            except Exception:
                pass
            self.collection = self.client.get_or_create_collection(
                name="hr_it_policies",
                metadata={"hnsw:space": "cosine"},
            )

        ids, docs, metas, files = [], [], [], []
        for md_file in sorted(self.docs_dir.glob("*.md")):
            file_chunks = self._chunk_markdown(md_file)
            if file_chunks:
                files.append(md_file.name)
            for cid, cdoc, cmeta in file_chunks:
                ids.append(cid)
                docs.append(cdoc)
                metas.append(cmeta)

        if ids:
            self.collection.upsert(ids=ids, documents=docs, metadatas=metas)
        return {
            "indexed_files": len(files),
            "indexed_chunks": len(ids),
            "files": files,
        }

    def list_documents(self) -> list[dict[str, Any]]:
        """List all indexed policy documents and their chunk counts."""
        total = self.collection.count()
        if total == 0:
            return []
        data = self.collection.get(include=["metadatas", "documents"])
        grouped: dict[str, dict[str, Any]] = {}
        for cid, doc, meta in zip(data["ids"], data["documents"], data["metadatas"]):
            src = meta.get("source", "unknown")
            if src not in grouped:
                grouped[src] = {
                    "source": src,
                    "doc_title": meta.get("doc_title", src),
                    "chunk_count": 0,
                    "sections": [],
                }
            grouped[src]["chunk_count"] += 1
            grouped[src]["sections"].append(
                {
                    "id": cid,
                    "section": meta.get("section", ""),
                    "preview": doc[:180].replace("\n", " ").strip(),
                }
            )
        return sorted(grouped.values(), key=lambda x: x["source"])

    @staticmethod
    def _stem_tokens(text: str) -> set[str]:
        stop = {
            "the", "and", "for", "with", "that", "this", "from", "are", "was",
            "were", "have", "has", "had", "can", "could", "would", "should",
            "what", "when", "where", "who", "how", "why", "want", "know",
            "about", "tell", "give", "more", "details", "full", "explain",
            "policy", "policies", "our", "your", "their", "employee", "employees",
            "get", "got", "does", "did", "many", "much", "days", "day", "work",
            "time", "year", "per", "not", "all", "any", "into", "over", "under",
        }
        tokens: set[str] = set()
        for raw in re.findall(r"[a-z0-9]+", text.lower()):
            if len(raw) < 3 or raw in stop:
                continue
            tokens.add(raw)
            if len(raw) > 4 and raw.endswith("ies"):
                tokens.add(raw[:-3] + "y")
            elif len(raw) > 4 and raw.endswith("es") and not raw.endswith(("ses", "xes", "zes")):
                tokens.add(raw[:-1])
                tokens.add(raw[:-2])
            elif len(raw) > 3 and raw.endswith("s") and not raw.endswith("ss"):
                tokens.add(raw[:-1])
        return tokens

    def search(
        self, query: str, top_k: int = 3, source_filter: str | None = None
    ) -> list[dict[str, Any]]:
        """Return top-k matching policy chunks with hybrid vector + lexical reranking.

        When source_filter (a policy filename like 'it_security_policy.md') is provided,
        only chunks from that document are searched.
        """
        total = self.collection.count()
        if total == 0:
            return []
        fetch_k = min(max(top_k * 2, 6), total)
        kwargs: dict[str, Any] = {"query_texts": [query], "n_results": fetch_k}
        if source_filter:
            kwargs["where"] = {"source": source_filter}
        res = self.collection.query(**kwargs)
        results = []
        if not res.get("documents") or not res["documents"][0]:
            return []
        q_tokens = self._stem_tokens(query)
        for doc, meta, dist in zip(
            res["documents"][0], res["metadatas"][0], res["distances"][0]
        ):
            distance = float(dist)
            similarity = max(0.0, min(1.0, 1.0 - distance))
            title_tokens = self._stem_tokens(
                f"{meta.get('doc_title', '')} {meta.get('section', '')}"
            )
            body_tokens = self._stem_tokens(doc)
            if q_tokens:
                title_overlap = len(q_tokens & title_tokens) / len(q_tokens)
                body_overlap = len(q_tokens & body_tokens) / len(q_tokens)
                lexical_boost = (0.35 * title_overlap) + (0.20 * body_overlap)
            else:
                lexical_boost = 0.0
            hybrid_score = similarity + lexical_boost
            results.append(
                {
                    "content": doc,
                    "source": meta.get("source", "unknown"),
                    "doc_title": meta.get("doc_title", ""),
                    "section": meta.get("section", ""),
                    "distance": round(distance, 4),
                    "similarity": round(similarity, 4),
                    "_hybrid_score": hybrid_score,
                }
            )
        results.sort(key=lambda r: r["_hybrid_score"], reverse=True)
        top = results[:top_k]
        for r in top:
            r.pop("_hybrid_score", None)
        return top
