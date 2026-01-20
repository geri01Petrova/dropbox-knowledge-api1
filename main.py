import os
import io
from datetime import datetime
from typing import List, Optional

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
import dropbox
from dropbox.files import FileMetadata

from docx import Document
from pypdf import PdfReader

app = FastAPI(title="Dropbox Knowledge API", version="1.0.0")

def require_api_key(x_api_key: Optional[str]):
    if not x_api_key or x_api_key != os.environ.get("API_KEY"):
        raise HTTPException(status_code=401, detail="Invalid API key")

def get_dbx() -> dropbox.Dropbox:
    return dropbox.Dropbox(
        oauth2_refresh_token=os.environ["DROPBOX_REFRESH_TOKEN"],
        app_key=os.environ["DROPBOX_APP_KEY"],
        app_secret=os.environ["DROPBOX_APP_SECRET"],
    )

KNOWLEDGE_ROOT = os.environ.get("KNOWLEDGE_ROOT", "/KnowledgeBase")

class SearchRequest(BaseModel):
    query: str
    top_k: int = 8

class SearchResult(BaseModel):
    doc_id: str
    title: str
    path: str
    snippet: str
    last_modified: str

class DocResponse(BaseModel):
    doc_id: str
    title: str
    source_path: str
    last_modified: str
    content_text: str

def extract_text_from_bytes(path: str, data: bytes) -> str:
    lower = path.lower()
    if lower.endswith(".txt") or lower.endswith(".md"):
        return data.decode("utf-8", errors="ignore")

    if lower.endswith(".pdf"):
        reader = PdfReader(io.BytesIO(data))
        texts = []
        for page in reader.pages:
            t = page.extract_text() or ""
            texts.append(t)
        return "\n".join(texts)

    if lower.endswith(".docx"):
        doc = Document(io.BytesIO(data))
        return "\n".join([p.text for p in doc.paragraphs])

    # fallback: не поддържаме
    return ""

def make_snippet(text: str, query: str, max_len: int = 300) -> str:
    if not text:
        return ""
    q = query.strip().lower()
    t = text.strip().replace("\n", " ")
    if not q:
        return t[:max_len]
    idx = t.lower().find(q)
    if idx == -1:
        return t[:max_len]
    start = max(0, idx - 80)
    end = min(len(t), idx + 220)
    return t[start:end][:max_len]

@app.post("/search", response_model=List[SearchResult])
def search(req: SearchRequest, x_api_key: Optional[str] = Header(default=None)):
    require_api_key(x_api_key)
    dbx = get_dbx()

    # 1) Листваме файловете в KNOWLEDGE_ROOT рекурсивно
    results = []
    try:
        res = dbx.files_list_folder(KNOWLEDGE_ROOT, recursive=True)
        entries = list(res.entries)
        while res.has_more:
            res = dbx.files_list_folder_continue(res.cursor)
            entries.extend(res.entries)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Dropbox list error: {e}")

    # 2) Филтър: само файлове (не папки)
    files: List[FileMetadata] = [e for e in entries if isinstance(e, FileMetadata)]

    # 3) Най-прост matching: query в filename или в path
    q = req.query.lower().strip()
    scored = []
    for f in files:
        name = f.name.lower()
        path = f.path_lower or ""
        score = 0
        if q in name:
            score += 10
        if q in path:
            score += 3
        if score > 0:
            scored.append((score, f))

    scored.sort(key=lambda x: x[0], reverse=True)
    top = [f for _, f in scored[: req.top_k]]

    # 4) За top файловете теглим малко текст и правим snippet
    for f in top:
        try:
            _, resp = dbx.files_download(f.path_lower)
            data = resp.content
            text = extract_text_from_bytes(f.name, data)
            snippet = make_snippet(text, req.query)
        except Exception:
            snippet = ""

        lm = f.client_modified.isoformat() if getattr(f, "client_modified", None) else ""
        results.append(
            SearchResult(
                doc_id=f.id,
                title=f.name,
                path=f.path_display or f.path_lower or "",
                snippet=snippet,
                last_modified=lm,
            )
        )
    return results

@app.get("/doc/{doc_id}", response_model=DocResponse)
def get_doc(doc_id: str, x_api_key: Optional[str] = Header(default=None)):
    require_api_key(x_api_key)
    dbx = get_dbx()

    # Търсим файла по ID: за MVP ще листнем пак и ще намерим match
    try:
        res = dbx.files_list_folder(KNOWLEDGE_ROOT, recursive=True)
        entries = list(res.entries)
        while res.has_more:
            res = dbx.files_list_folder_continue(res.cursor)
            entries.extend(res.entries)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Dropbox list error: {e}")

    file_meta = None
    for e in entries:
        if isinstance(e, FileMetadata) and e.id == doc_id:
            file_meta = e
            break

    if not file_meta:
        raise HTTPException(status_code=404, detail="Document not found")

    try:
        _, resp = dbx.files_download(file_meta.path_lower)
        data = resp.content
        text = extract_text_from_bytes(file_meta.name, data)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Dropbox download error: {e}")

    if not text:
        text = "(Няма извлечим текст от този формат за MVP.)"

    lm = file_meta.client_modified.isoformat() if getattr(file_meta, "client_modified", None) else ""
    return DocResponse(
        doc_id=file_meta.id,
        title=file_meta.name,
        source_path=file_meta.path_display or file_meta.path_lower or "",
        last_modified=lm,
        content_text=text[:20000],  # ограничаваме дължина
    )
