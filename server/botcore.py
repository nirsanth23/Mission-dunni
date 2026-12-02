"""
Nextcloud folder bot with retrieval-augmented answering.

Watches a shared Nextcloud folder and:
  * answers question documents (.pdf/.docx/.txt/.md) into a <name>_answers.md file
  * reads every question in a screenshot (.png/.jpg) and answers them in the form
    they call for. When they are all multiple choice the image is renamed with the
    answers: "c-<name>", "a+c-<name>" (select all that apply), "1c_2a+d-<name>"
    (several questions). Anything else (fill in the blanks, short answer, open-ended,
    or a mix) gets every answer in a <name>_answer.md beside it

Both paths are grounded in a knowledge base built from the reference material
you drop in the folder's knowledge/ subfolder (lecture notes, textbook chapters,
past papers). The bot embeds that material once, keeps the index on disk, and
re-embeds only files whose WebDAV etag changed.
"""

import ast
import base64
import collections
import io
import math
import operator
import os
import random
import re
import threading
import time
import zipfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from posixpath import join as urljoin_path
from typing import Literal
from urllib.parse import unquote, quote

import requests
from requests.auth import HTTPBasicAuth
from pydantic import BaseModel, Field, field_validator

# Libraries for file parsing
import pypdf
from docx import Document

import providers
import rag

# ================= CONFIGURATION =================
# Per-user values (API key, share link, knowledge folder) are passed in through
# BotConfig. Only deployment-wide tuning lives in the environment.

SUFFIX = "_answers.md"  # The suffix added to document answer files
# Screenshots that are not multiple choice cannot be answered by a rename, so
# their answer is written next to the image instead.
IMAGE_SUFFIX = "_answer.md"  # .md so Nextcloud's viewer renders tables and headings
# Answers written before the switch to .md still mark their screenshot as done.
LEGACY_IMAGE_SUFFIX = "_answer.txt"
HTTP_TIMEOUT = 60  # seconds; without this a stalled WebDAV call hangs the bot forever

LOCAL_EMBEDDING_MODEL = os.environ.get("LOCAL_EMBEDDING_MODEL", rag.DEFAULT_LOCAL_EMBEDDING_MODEL)
RAG_TOP_K = int(os.environ.get("RAG_TOP_K", "8"))
# Cosine floor. Below ~0.2 the passage is usually unrelated, and feeding
# unrelated context in makes answers worse than no context at all.
RAG_MIN_SCORE = float(os.environ.get("RAG_MIN_SCORE", "0.2"))
# The local bge model scores everything higher (unrelated text sits around 0.4-0.5),
# so its floor is higher too.
LOCAL_RAG_MIN_SCORE = float(os.environ.get("LOCAL_RAG_MIN_SCORE", "0.55"))
# How often to re-scan the knowledge folder for added/changed/removed files.
KB_SYNC_INTERVAL = int(os.environ.get("KB_SYNC_INTERVAL", "300"))
# Skip absurdly large reference files rather than spending the embedding budget.
MAX_KB_FILE_BYTES = int(os.environ.get("MAX_KB_FILE_BYTES", str(25 * 1024 * 1024)))

DOC_EXTENSIONS = (".pdf", ".docx", ".txt", ".md")
IMG_EXTENSIONS = (".png", ".jpg", ".jpeg")

# A failed file is retried this many times in total, waiting RETRY_DELAYS seconds between
# attempts, before it is marked error- (images) or skipped (documents).
MAX_ATTEMPTS = int(os.environ.get("MAX_ATTEMPTS", "3"))
RETRY_DELAYS = (15, 60, 180)
# Answer every MCQ twice independently (a third time on disagreement). Costs about 2x per MCQ.
MCQ_DOUBLE_CHECK = os.environ.get("MCQ_DOUBLE_CHECK", "1").lower() not in ("0", "false", "no")
MCQ_LETTERS = ("a", "b", "c", "d", "e", "f", "g", "h")

IMAGE_MIME_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}

# ================= LOGGING =================
# Each bot runs in its own thread. The module-level helpers below log through a
# thread-local sink so every user's output lands in their own log buffer.

_local = threading.local()


def log(message):
    sink = getattr(_local, "sink", None)
    (sink or print)(message)


class BotConfig:
    def __init__(self, api_key, share_link, knowledge_subfolder="knowledge", index_dir="./rag_index",
                 provider=providers.DEFAULT_PROVIDER):
        self.api_key = api_key
        self.provider = providers.get(provider)
        self.share_link = share_link
        self.knowledge_subfolder = (knowledge_subfolder or "").strip("/")
        self.index_dir = index_dir


def get_webdav_config(share_link):
    """Parses share link to get WebDAV URL and Auth token."""
    share_link = share_link.rstrip('/')
    token = share_link.split('/')[-1]
    base_url = share_link.split('/s/')[0]
    webdav_url = f"{base_url}/public.php/webdav"
    return webdav_url, token


def _url_for(webdav_url, path):
    """Build a request URL for a path relative to the share root."""
    path = path.strip("/")
    if not path:
        return webdav_url
    return f"{webdav_url}/{quote(path)}"


# ================= WEBDAV =================

PROPFIND_BODY = """<?xml version="1.0" encoding="utf-8" ?>
<d:propfind xmlns:d="DAV:">
  <d:prop>
    <d:resourcetype/>
    <d:getcontentlength/>
    <d:getetag/>
    <d:getlastmodified/>
  </d:prop>
</d:propfind>"""


def list_entries(webdav_url, auth, path=""):
    """
    Lists the immediate children of a folder via PROPFIND.

    Returns dicts of {path, name, is_dir, size, etag}, where `path` is relative
    to the share root so nested knowledge folders stay addressable.
    """
    url = _url_for(webdav_url, path)
    try:
        response = requests.request(
            "PROPFIND", url, auth=auth,
            headers={"Depth": "1", "Content-Type": "application/xml"},
            data=PROPFIND_BODY.encode("utf-8"),
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException as e:
        log(f"Connection error listing {path or '/'}: {e}")
        return []

    if response.status_code != 207:  # 207 Multi-Status is success for WebDAV
        log(f"Error listing {path or '/'}: {response.status_code}")
        return []

    try:
        root = ET.fromstring(response.content)
    except ET.ParseError as e:
        log(f"Malformed PROPFIND response for {path or '/'}: {e}")
        return []

    entries = []
    base_depth = len([p for p in path.strip("/").split("/") if p])

    for resp in root.iter("{DAV:}response"):
        href = resp.find("{DAV:}href")
        if href is None or not href.text:
            continue

        # href is server-absolute (/public.php/webdav/sub/file.pdf); everything
        # after the webdav root is the path relative to the share.
        decoded = unquote(href.text)
        marker = "/public.php/webdav"
        if marker in decoded:
            rel = decoded.split(marker, 1)[1]
        else:
            rel = decoded
        rel = rel.strip("/")

        parts = [p for p in rel.split("/") if p]
        # Depth:1 includes the folder itself; keep only its direct children.
        if len(parts) != base_depth + 1:
            continue

        propstat = resp.find("{DAV:}propstat")
        prop = propstat.find("{DAV:}prop") if propstat is not None else None
        is_dir = prop is not None and prop.find("{DAV:}resourcetype/{DAV:}collection") is not None

        def _text(tag):
            node = prop.find(tag) if prop is not None else None
            return node.text if node is not None and node.text else ""

        entries.append({
            "path": rel,
            "name": parts[-1],
            "is_dir": is_dir,
            "size": int(_text("{DAV:}getcontentlength") or 0),
            "etag": _text("{DAV:}getetag").strip('"'),
        })

    return entries


def walk_files(webdav_url, auth, path="", max_depth=4):
    """Recursively collect file entries beneath `path` (folders are not returned)."""
    if max_depth < 0:
        return []
    found = []
    for entry in list_entries(webdav_url, auth, path):
        if entry["is_dir"]:
            found.extend(walk_files(webdav_url, auth, entry["path"], max_depth - 1))
        else:
            found.append(entry)
    return found


def download_file(webdav_url, path, auth):
    """Downloads a file into memory."""
    try:
        response = requests.get(_url_for(webdav_url, path), auth=auth, timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        log(f"Download error for {path}: {e}")
        return None
    if response.status_code == 200:
        return io.BytesIO(response.content)
    log(f"Download failed for {path}: {response.status_code}")
    return None


def upload_file(webdav_url, path, content, auth):
    """Uploads text content as a file."""
    try:
        response = requests.put(
            _url_for(webdav_url, path), data=content.encode("utf-8"),
            auth=auth, timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException as e:
        log(f"Upload error for {path}: {e}")
        return False
    return response.status_code in [200, 201, 204]


def rename_file(webdav_url, old_path, new_path, auth):
    """Renames a file in WebDAV using MOVE."""
    headers = {"Destination": _url_for(webdav_url, new_path)}
    try:
        response = requests.request(
            "MOVE", _url_for(webdav_url, old_path),
            headers=headers, auth=auth, timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException as e:
        log(f"Rename error for {old_path}: {e}")
        return False
    return response.status_code in [201, 204]


# ================= TEXT EXTRACTION =================

def extract_text_from_pdf(file_stream):
    try:
        reader = pypdf.PdfReader(file_stream)
        # extract_text() returns None on pages with no text layer.
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception as e:
        return f"Error reading PDF: {e}"


def extract_text_from_docx(file_stream):
    try:
        doc = Document(file_stream)
        parts = [para.text for para in doc.paragraphs]
        # Tables often hold the actual definitions in lecture handouts.
        for table in doc.tables:
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                if cells:
                    parts.append(" | ".join(cells))
        return "\n".join(parts)
    except Exception as e:
        return f"Error reading DOCX: {e}"


def extract_text(path, file_stream):
    """Dispatch on extension. Returns "" when the format has no text to give."""
    lower = path.lower()
    if lower.endswith(".pdf"):
        return extract_text_from_pdf(file_stream)
    if lower.endswith(".docx"):
        return extract_text_from_docx(file_stream)
    if lower.endswith((".txt", ".md")):
        try:
            return file_stream.read().decode("utf-8", errors="replace")
        except Exception as e:
            return f"Error reading text file: {e}"
    return ""


# ================= ANSWER GENERATION =================


SYSTEM_PROMPT = (
    "You are a teaching assistant answering coursework questions. "
    "When reference material is supplied, ground your answers in it and cite the "
    "passages you used as [1], [2], ... matching the numbered sources. "
    "If the reference material does not cover a question, answer from your own "
    "knowledge and say explicitly that it was not covered by the provided sources. "
    "Never invent a citation. "
    # Answers are read in Nextcloud's Markdown viewer, which renders tables but not LaTeX.
    "Format for a Markdown viewer: write formulas in plain text with Unicode symbols "
    "(×, ÷, √, ², ≤, Σ), never LaTeX or $...$; use Markdown tables for tabulated results."
)


KIND_LABELS = {
    'mcq_single': 'multiple choice (one answer)',
    'mcq_multi': 'multiple choice (select all that apply)',
    'fill_blank': 'fill in the blanks',
    'short_answer': 'short answer',
    'open_ended': 'open-ended',
}
MCQ_KINDS = ('mcq_single', 'mcq_multi')
# Older or looser names a JSON-mode model may still produce.
_KIND_ALIASES = {'mcq': 'mcq_single', 'multiple_choice': 'mcq_single', 'single': 'mcq_single',
                 'multi': 'mcq_multi', 'multiple_answer': 'mcq_multi', 'fill_in_the_blank': 'fill_blank',
                 'fill_in_blank': 'fill_blank', 'blank': 'fill_blank'}
# More questions than this in one screenshot is almost certainly a misread page.
MAX_QUESTIONS_PER_IMAGE = 10

# Wording that settles single vs multiple answers regardless of how the image was classified.
_MULTI_HINT = re.compile(r"select one or more|select all|all that apply|more than one|"
                         r"(?:choose|select|pick|tick|mark) (?:two|three|four|2|3|4)\b", re.IGNORECASE)
_SINGLE_HINT = re.compile(r"select one(?! or more)\b|choose one\b|only one\b", re.IGNORECASE)


class ImageQuestion(BaseModel):
    """One question in a screenshot, and therefore how it has to be answered."""

    kind: Literal['mcq_single', 'mcq_multi', 'fill_blank', 'short_answer', 'open_ended'] = Field(
        description="'mcq_single' when a closed set of options is shown and exactly one is chosen "
                    "(radio buttons, 'Select one:', true/false). "
                    "'mcq_multi' when several options may be chosen (checkboxes, 'Select one or more:', "
                    "'select all that apply', 'choose two'). "
                    "'fill_blank' when the text has gaps, underscores, empty boxes or in-sentence "
                    "dropdowns to fill in. "
                    "'short_answer' for a single definite typed answer: a definition, a term, a "
                    "calculation, a one-line factual question. "
                    "'open_ended' for discussion, explanation, comparison, justification or an essay."
    )
    question: str = Field(description="The question text exactly as shown, including any instruction such as "
                                      "'Select one:', and any scenario, data, code or table it depends on "
                                      "(repeat shared context if several questions use it). For 'fill_blank', "
                                      "mark each gap as [1], [2], ...")
    options: list[str] = Field(
        description="For 'mcq_single' and 'mcq_multi', each answer option in order including its letter "
                    "or number. An empty list for any other kind."
    )
    needs_calculation: bool = Field(description="True when answering requires numeric calculation "
                                                "(formulas, rates, times, sizes, percentages).")

    @field_validator("kind", mode="before")
    @classmethod
    def _normalize_kind(cls, v):
        if not isinstance(v, str):
            return v
        v = v.strip().lower().replace("-", "_").replace(" ", "_")
        return _KIND_ALIASES.get(v, v)


class ImageQuestions(BaseModel):
    questions: list[ImageQuestion] = Field(
        description="Every question visible in the screenshot, in the order shown. Usually just one."
    )


class MCQAnswer(BaseModel):
    # Field order matters: models write JSON top to bottom, so the working has to come
    # before the letters. With the letters first, a model without hidden reasoning commits
    # to a guess and only then works the problem out (and may contradict its own answer).
    working: str = Field(description="Work the problem out step by step before choosing: do any "
                                     "calculation in full, then check every option against the result.")
    letters: list[Literal['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h']] = Field(
        description="The correct option letters. Exactly one for a single-answer question; every "
                    "correct one for a select-all question."
    )
    confidence: Literal['high', 'medium', 'low']
    justification: str = Field(description="One or two sentences, citing sources as [1], [2] when used.")

    @field_validator("letters", mode="before")
    @classmethod
    def _lower_letters(cls, v):
        if isinstance(v, str):
            v = re.split(r"[\s,+/&]+", v)
        if isinstance(v, list):
            return [x.strip().strip("().").lower() for x in v if isinstance(x, str) and x.strip()]
        return v

    @field_validator("confidence", mode="before")
    @classmethod
    def _lower(cls, v):
        return v.strip().lower() if isinstance(v, str) else v


@dataclass
class MCQResult:
    """The settled answer to one MCQ after the independent double-check."""
    letters: list
    confidence: str
    justification: str
    uncertain: bool = False
    # Why it is uncertain, and what the other attempts said; goes into the answer file.
    note: str = ""


# ================= CALCULATOR =================
# Models are weakest at arithmetic, so for calculation questions the model writes the
# expressions and this evaluates them. Only arithmetic is allowed: no attributes, no
# imports, no strings, bounded exponents and magnitudes.

class CalcStep(BaseModel):
    name: str = Field(description="Short identifier for the value, e.g. old_time. Letters, digits, underscore.")
    expression: str = Field(description="Arithmetic only: numbers, + - * / // % **, parentheses, "
                                        "sqrt log log2 log10 exp ceil floor abs round min max, pi, e, "
                                        "and names of earlier steps.")
    meaning: str = Field(description="What the value is, with its unit.")


class CalcPlan(BaseModel):
    steps: list[CalcStep] = Field(description="The calculations needed, in order. Empty if none.")


_CALC_FUNCS = {n: getattr(math, n) for n in ("sqrt", "log", "log2", "log10", "exp", "ceil", "floor")}
_CALC_FUNCS.update({"abs": abs, "round": round, "min": min, "max": max})
_CALC_CONSTS = {"pi": math.pi, "e": math.e}
_CALC_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
             ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
             ast.Pow: operator.pow}
_CALC_LIMIT = 1e100


def safe_eval(expression, names):
    """Evaluate an arithmetic expression. Raises ValueError for anything else."""
    if len(expression) > 300:
        raise ValueError("expression too long")

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in names:
                return names[node.id]
            if node.id in _CALC_CONSTS:
                return _CALC_CONSTS[node.id]
            raise ValueError(f"unknown name '{node.id}'")
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = ev(node.operand)
            return value if isinstance(node.op, ast.UAdd) else -value
        if isinstance(node, ast.BinOp) and type(node.op) in _CALC_OPS:
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 256:
                raise ValueError("exponent too large")
            result = _CALC_OPS[type(node.op)](left, right)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id in _CALC_FUNCS and not node.keywords and len(node.args) <= 4):
            result = _CALC_FUNCS[node.func.id](*[ev(a) for a in node.args])
        else:
            raise ValueError(f"'{ast.unparse(node)}' is not plain arithmetic")
        if isinstance(result, complex) or abs(result) > _CALC_LIMIT:
            raise ValueError("result out of range")
        return result

    try:
        return ev(ast.parse(expression.strip(), mode="eval"))
    except (SyntaxError, ZeroDivisionError, OverflowError, TypeError) as exc:
        raise ValueError(str(exc) or exc.__class__.__name__)


def run_calc_plan(plan):
    """Evaluate the steps in order. Returns [(step, value or None, error or None)]."""
    names, out = {}, []
    for step in plan.steps[:20]:
        name = re.sub(r"\W", "_", step.name.strip()) or f"step{len(out) + 1}"
        try:
            value = safe_eval(step.expression, names)
            names[name] = value
            out.append((step, value, None))
        except ValueError as exc:
            out.append((step, None, str(exc)))
    return out


# ================= PROCESSING =================


def is_answer_file(name):
    """Our own output, which must never be treated as a new question."""
    return name.endswith((SUFFIX, IMAGE_SUFFIX, LEGACY_IMAGE_SUFFIX))


# 'error-x.png', 'c-x.png', 'a+c-x.png' (select all), '1c_2a+d-x.png' (several questions),
# each optionally with '~' after the letters when the answer is uncertain ('c~-x.png').
_LETTERS = r"[a-h](?:\+[a-h])*~?"
ANSWERED_IMAGE = re.compile(rf"^(?:error-|{_LETTERS}-|\d+{_LETTERS}(?:_\d+{_LETTERS})+-)", re.IGNORECASE)


def already_answered_image(name):
    """MCQ images are renamed with their answer letters (or 'error-') once handled."""
    return bool(ANSWERED_IMAGE.match(name))


def looks_complete(name, data):
    """
    False when a file is visibly truncated, i.e. still being uploaded.

    Each format has an end marker, so a half-written file can be told apart from a
    finished one without waiting for its size to settle.
    """
    lower = name.lower()
    if not data:
        return False
    if lower.endswith(".png"):
        return b"IEND" in data[-64:]
    if lower.endswith((".jpg", ".jpeg")):
        return b"\xff\xd9" in data[-64:]
    if lower.endswith(".pdf"):
        return b"%%EOF" in data[-2048:]
    if lower.endswith(".docx"):
        return zipfile.is_zipfile(io.BytesIO(data))
    return True


def format_source_note(hits):
    """Footer listing the retrieved passages behind an answer file."""
    if not hits:
        return "\n\n---\n\n*No course material matched; answered from model knowledge only.*"
    return (
        "\n\n---\n\n## Sources used\n\n"
        + "\n".join(f"{i}. `{h.chunk.source}` (relevance {h.score:.2f})" for i, h in enumerate(hits, 1))
    )


# ================= BOT =================

class FolderBot:
    """One user's bot: a Nextcloud share, an AI provider key and a private index."""

    def __init__(self, config, log_sink=None):
        self.config = config
        self.log_sink = log_sink
        self.stop_event = threading.Event()
        self.reindex_requested = threading.Event()
        # path -> {count, retry_at, gave_up}; see _fail()
        self.failures = {}
        self.provider = config.provider
        self.client = providers.make_client(self.provider, config.api_key)
        self.subfolder = config.knowledge_subfolder
        self.webdav_url, token = get_webdav_config(config.share_link)
        self.auth = HTTPBasicAuth(token, "")
        if self.provider.embedding_model:
            self.embedder = rag.Embedder(self.client, model=self.provider.embedding_model)
            self.min_score = RAG_MIN_SCORE
        else:
            self.embedder = rag.LocalEmbedder(LOCAL_EMBEDDING_MODEL)
            self.min_score = LOCAL_RAG_MIN_SCORE
        # The index records which model built it, so switching provider rebuilds it.
        self.store = rag.VectorStore(config.index_dir, embedding_model=self.embedder.model)

    def stop(self):
        self.stop_event.set()

    def kb_root_matches(self, path):
        """True when `path` belongs to the knowledge folder (or everything, if unset)."""
        if not self.subfolder:
            return True
        return path == self.subfolder or path.startswith(self.subfolder + "/")

    def sync_knowledge_base(self, force=False):
        """
        Bring the vector index in line with the knowledge folder.

        Adds new files, re-embeds files whose etag changed, drops files that were
        deleted. Returns the number of documents (re)indexed.
        """
        log(f"[rag] Syncing knowledge base from '{self.subfolder or '/'}'...")
        entries = walk_files(self.webdav_url, self.auth, self.subfolder)
        candidates = [e for e in entries if e["path"].lower().endswith(DOC_EXTENSIONS)]

        if not candidates:
            log(f"[rag] No reference documents found in '{self.subfolder or '/'}'. "
                  "Answers will fall back to the model's own knowledge.")

        seen = set()
        indexed = 0

        for entry in candidates:
            path = entry["path"]
            seen.add(path)

            if entry["size"] > MAX_KB_FILE_BYTES:
                log(f"[rag] Skipping {path}: {entry['size'] / 1e6:.1f} MB exceeds MAX_KB_FILE_BYTES.")
                continue

            # The etag changes whenever Nextcloud sees new content, so it is a free
            # change check that avoids downloading unchanged files at all.
            fingerprint = entry["etag"] or ""
            if not force and fingerprint and self.store.is_current(path, fingerprint):
                continue

            stream = download_file(self.webdav_url, path, self.auth)
            if not stream:
                continue
            data = stream.getvalue()
            if not fingerprint:
                # No etag from the server: fall back to hashing the bytes.
                fingerprint = rag.fingerprint_bytes(data)
                if not force and self.store.is_current(path, fingerprint):
                    continue

            text = extract_text(path, io.BytesIO(data))
            if text.startswith("Error reading"):
                log(f"[rag] {path}: {text}")
                continue

            chunks = rag.chunk_text(text)
            if not chunks:
                log(f"[rag] {path}: no extractable text (scanned PDF?), skipping.")
                continue

            log(f"[rag] Embedding {path} ({len(chunks)} chunks)...")
            try:
                vectors = self.embedder.embed(chunks)
            except RuntimeError as e:
                log(f"[rag] {e}")
                continue

            self.store.upsert_document(path, fingerprint, chunks, vectors)
            indexed += 1

        # Drop documents that disappeared from the share.
        for stale in self.store.known_sources() - seen:
            log(f"[rag] Removing deleted document from index: {stale}")
            self.store.remove_document(stale)
            indexed += 1

        if indexed:
            self.store.save()
        log(f"[rag] Knowledge base ready: {self.store.stats()}")
        return indexed

    def retrieve(self, queries, top_k=RAG_TOP_K):
        """Embed the queries and return the best-matching chunks across all of them."""
        if not self.store.chunks or not queries:
            return []
        try:
            query_vectors = self.embedder.embed_queries(queries)
        except RuntimeError as e:
            log(f"[rag] Retrieval failed, answering without context: {e}")
            return []
        return self.store.search(query_vectors, top_k=top_k, min_score=self.min_score)

    # ---- failures and retries ----
    # A failed file is left untouched and retried a few times with a growing delay, so a
    # network blip or a rate limit does not condemn it. Only the last failure is final.

    def _due(self, path):
        """False while a failed file waits for its retry, or after it was given up on."""
        state = self.failures.get(path)
        return state is None or (not state["gave_up"] and time.time() >= state["retry_at"])

    def _attempt(self, path):
        """1-based number of the attempt about to be made on this file."""
        state = self.failures.get(path)
        return state["count"] + 1 if state else 1

    def _fail(self, path, reason):
        """Record a failed attempt. Returns True when that was the last one allowed."""
        state = self.failures.setdefault(path, {"count": 0, "retry_at": 0, "gave_up": False})
        state["count"] += 1
        if state["count"] >= MAX_ATTEMPTS:
            state["gave_up"] = True
            log(f"  Failed: {reason}. Giving up after {MAX_ATTEMPTS} attempts.")
            return True
        delay = RETRY_DELAYS[min(state["count"], len(RETRY_DELAYS)) - 1]
        state["retry_at"] = time.time() + delay
        log(f"  Failed: {reason}. Will retry in {delay}s (attempt {state['count']} of {MAX_ATTEMPTS}).")
        return False

    def _give_up(self, path, reason):
        """For problems a retry cannot fix (an empty document): stop looking at the file."""
        self.failures[path] = {"count": MAX_ATTEMPTS, "retry_at": 0, "gave_up": True}
        log(f"  {reason}. Skipping this file.")

    def _succeeded(self, path):
        self.failures.pop(path, None)

    def _check_fatal(self, exc):
        """Re-raise as FatalProviderError when no retry can help (bad key, no credit)."""
        reason = providers.fatal_reason(exc)
        if reason:
            raise providers.FatalProviderError(f"{self.provider.label}: {reason}") from exc

    # ---- documents ----

    def generate_answers_from_text(self, text, hits):
        context = rag.format_context(hits)
        if context:
            context_block = (
                "REFERENCE MATERIAL (retrieved from the course knowledge base):\n"
                f"{context}\n\n"
            )
        else:
            context_block = (
                "REFERENCE MATERIAL: none available. Answer from your own knowledge "
                "and note that no course material was retrieved.\n\n"
            )

        prompt = (
            "The following text is extracted from a document containing questions. "
            "Identify the questions and provide clear, detailed answers to them. "
            "Format the output in Markdown.\n\n"
            f"{context_block}"
            f"DOCUMENT CONTENT:\n{text[:30000]}"  # Limit context if file is huge
        )
        # Errors propagate: the caller retries, rather than uploading the error as an answer.
        response = self.client.chat.completions.create(
            model=self.provider.text_model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
        )
        content = (response.choices[0].message.content or "").strip()
        if not content:
            raise RuntimeError("empty answer")
        return content

    # ---- screenshots: reading ----

    def _read_image_once(self, data, filename):
        base64_image = base64.b64encode(data).decode("utf-8")
        ext = os.path.splitext(filename)[1].lower()
        mime = IMAGE_MIME_TYPES.get(ext, "image/png")
        parsed = providers.structured(
            self.client, self.provider, self.provider.vision_model,
            [{
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "This screenshot shows coursework. Find every question in it (usually one, "
                                "sometimes several), decide what kind each is, and transcribe each exactly "
                                "as shown together with its answer options if it has any. Do not answer them. "
                                "Only call a question multiple choice if the image actually shows the options "
                                "to choose from — a question that merely has one correct short answer is not "
                                "multiple choice. Look closely at whether one or several options may be "
                                "selected (round radio buttons vs square checkboxes, 'Select one' vs "
                                "'Select one or more').",
                    },
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64_image}"}},
                ],
            }],
            ImageQuestions,
            max_tokens=4000,
        )
        return parsed.questions[:MAX_QUESTIONS_PER_IMAGE] if parsed else []

    @staticmethod
    def _read_problems(questions):
        """Signs that the screenshot was misread, which a second look usually fixes."""
        if not questions:
            return ["no question found"]
        problems = []
        for i, q in enumerate(questions, 1):
            if not q.question.strip():
                problems.append(f"question {i} is empty")
            if q.kind in MCQ_KINDS:
                if len(q.options) < 2:
                    problems.append(f"question {i} is multiple choice but has {len(q.options)} options")
                elif len({o.strip().lower() for o in q.options}) < len(q.options):
                    problems.append(f"question {i} has duplicate options")
        return problems

    def read_image_questions(self, data, filename):
        """
        Find every question in a screenshot, classify each and transcribe it.

        A reading that looks wrong gets a second look; whichever reading has fewer
        problems is kept. Single vs multiple answers is then checked against the
        question's own wording.
        """
        questions = self._read_image_once(data, filename)
        problems = self._read_problems(questions)
        if problems:
            log(f"  The reading looks wrong ({'; '.join(problems)}). Reading the image again...")
            second = self._read_image_once(data, filename)
            if len(self._read_problems(second)) < len(problems):
                questions = second

        for i, q in enumerate(questions, 1):
            # A claimed MCQ without transcribed options cannot be answered by a letter,
            # so demote it rather than renaming the file on a guess.
            if q.kind in MCQ_KINDS and len(q.options) < 2:
                q.kind, q.options = "short_answer", []
            elif q.kind == "mcq_single" and _MULTI_HINT.search(q.question):
                log(f"  Q{i}: wording says several answers may be chosen; treating as select-all.")
                q.kind = "mcq_multi"
            elif q.kind == "mcq_multi" and _SINGLE_HINT.search(q.question) and not _MULTI_HINT.search(q.question):
                log(f"  Q{i}: wording says only one answer; treating as single-answer.")
                q.kind = "mcq_single"
        return [q for q in questions if q.question.strip()]

    # ---- screenshots: answering ----

    def calculate(self, question, label):
        """
        Have the model set up the calculation and compute it here exactly.

        Returns a prompt block with the computed values, or "" when there is nothing to add.
        """
        options = ("\nOPTIONS:\n" + "\n".join(question.options)) if question.options else ""
        try:
            plan = providers.structured(
                self.client, self.provider, self.provider.text_model,
                [{"role": "user", "content":
                    f"QUESTION:\n{question.question}{options}\n\n"
                    "Write the calculations needed to answer this as named steps; a calculator will "
                    "evaluate them exactly. Do not compute any values yourself. Convert units inside the "
                    "expressions (e.g. 2 GHz -> 2e9, 10% -> 0.10) and name intermediate values so later "
                    "steps can use them. Include a step for each quantity the options could be compared "
                    "against (e.g. a ratio and a percentage change)."}],
                CalcPlan,
                max_tokens=2000,
            )
        except Exception as exc:
            self._check_fatal(exc)
            log(f"{label} Calculation setup failed ({exc}); answering without it.")
            return ""

        results = run_calc_plan(plan)
        lines = []
        for step, value, error in results:
            if error:
                lines.append(f"- {step.name} = (could not compute `{step.expression}`: {error})")
            else:
                shown = f"{value:.10g}" if isinstance(value, float) else str(value)
                lines.append(f"- {step.name} = {step.expression} = {shown}   ({step.meaning})")
        if not any(value is not None for _, value, _ in results):
            return ""
        log(f"{label} Calculated {sum(v is not None for _, v, _ in results)} values on the server.")
        return (
            "COMPUTED VALUES (evaluated exactly by a calculator from the set-up below; use these numbers "
            "instead of doing the arithmetic yourself, but check the set-up matches the question):\n"
            + "\n".join(lines) + "\n\n"
        )

    def answer_mcq(self, question, hits, calc_block=""):
        """One attempt at the correct option(s). Returns a validated MCQAnswer."""
        options_text = "\n".join(question.options)
        context = rag.format_context(hits, max_chars=8000)
        context_block = (
            f"REFERENCE MATERIAL from the course knowledge base:\n{context}\n\n"
            if context else
            "REFERENCE MATERIAL: none retrieved; rely on your own knowledge.\n\n"
        )
        count = min(len(question.options), len(MCQ_LETTERS))
        mapping = ", ".join(f"{i}={MCQ_LETTERS[i - 1]}" for i in range(1, count + 1))
        if question.kind == "mcq_multi":
            task = ("This is a select-all-that-apply question: choose EVERY correct option, and only those. "
                    "If the question says how many to choose, choose exactly that many.")
        else:
            task = "Choose the single correct option."

        prompt = (
            f"{context_block}{calc_block}"
            f"QUESTION:\n{question.question}\n\nOPTIONS:\n{options_text}\n\n"
            f"Work the problem out first in `working`, then answer. {task} "
            f"Report options as letters a-{MCQ_LETTERS[count - 1]}; if they are numbered, map {mapping}. "
            "The letters must be the ones your working arrives at. Prefer the reference material "
            "over your own recollection when they disagree."
        )

        answer = providers.structured(
            self.client, self.provider, self.provider.text_model,
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            MCQAnswer,
            max_tokens=6000,  # room for the working
        )
        valid = MCQ_LETTERS[:count]
        letters = sorted({x for x in answer.letters if x in valid})
        if not letters:
            raise RuntimeError(f"no valid option among {answer.letters}")
        if question.kind == "mcq_single" and len(letters) > 1:
            raise RuntimeError(f"chose {len(letters)} options for a single-answer question")
        answer.letters = letters
        return answer

    def _parallel(self, fn, n):
        """Run fn() n times at once. Returns (answers, errors). Fatal errors propagate."""
        def task():
            _local.sink = self.log_sink  # log() is per thread
            return fn()

        answers, errors = [], []
        with ThreadPoolExecutor(max_workers=n) as pool:
            for future in [pool.submit(task) for _ in range(n)]:
                try:
                    answers.append(future.result())
                except Exception as exc:
                    self._check_fatal(exc)
                    errors.append(exc)
        return answers, errors

    def answer_mcq_checked(self, question, hits, calc_block, label):
        """
        Answer twice independently; when the two disagree, a third attempt breaks the tie.

        Any disagreement, or low confidence, marks the result uncertain.
        """
        attempt = lambda: self.answer_mcq(question, hits, calc_block)  # noqa: E731
        if not MCQ_DOUBLE_CHECK:
            answers, errors = self._parallel(attempt, 1)
        else:
            answers, errors = self._parallel(attempt, 2)
        if not answers:
            raise errors[0]

        def key(a):
            return tuple(a.letters)

        def fmt(a):
            return "+".join(a.letters)

        uncertain, note = False, ""
        if len(answers) == 2 and key(answers[0]) != key(answers[1]):
            log(f"{label} Two attempts disagree ({fmt(answers[0])} vs {fmt(answers[1])}); asking a third time...")
            extra, _ = self._parallel(attempt, 1)
            answers += extra
            uncertain = True

        votes = collections.Counter(key(a) for a in answers)
        winner_key, winner_votes = votes.most_common(1)[0]
        if winner_votes == 1 and len(answers) > 1:
            # No majority: prefer the most confident attempt.
            rank = {"high": 0, "medium": 1, "low": 2}
            winner_key = key(min(answers, key=lambda a: rank[a.confidence]))
        agreeing = [a for a in answers if key(a) == winner_key]
        best = agreeing[0]
        confidence = max((a.confidence for a in agreeing), key=lambda c: {"high": 0, "medium": 1, "low": 2}[c])
        if confidence == "low":
            uncertain = True

        if len(answers) > 1:
            tally = ", ".join(f"{'+'.join(k)}: {v}" for k, v in votes.most_common())
            note = f"Independent attempts: {tally}."
            others = [a for a in answers if key(a) != winner_key]
            for a in others:
                note += f"\n\nAlternative **{', '.join(a.letters)}** ({a.confidence}): {a.justification}"
        elif MCQ_DOUBLE_CHECK:
            note = "Only one attempt succeeded, so this answer was not double-checked."
        return MCQResult(letters=list(winner_key), confidence=confidence,
                         justification=best.justification, uncertain=uncertain, note=note)

    def answer_written_question(self, question, hits, calc_block=""):
        """Answer a non-MCQ question as prose. Returns Markdown text."""
        context = rag.format_context(hits, max_chars=8000)
        context_block = (
            f"REFERENCE MATERIAL from the course knowledge base:\n{context}\n\n"
            if context else
            "REFERENCE MATERIAL: none retrieved; answer from your own knowledge and say so.\n\n"
        )

        if question.kind == "fill_blank":
            shape = (
                "This is a fill-in-the-blanks question; the gaps are marked [1], [2], ... "
                "Reply with ONLY the answer for every gap, in order, as a numbered list ('1. word'), "
                "one gap per line. Each answer is just the word or phrase that goes in the gap. "
                "No justification, citations, headings or any other text."
            )
        elif question.needs_calculation:
            # Structured exam answers: the marker wants formula -> substitution -> result.
            shape = (
                "This is a structured calculation question. Answer it the way it would be written in "
                "an exam, concisely. For each part (label them (a), (b), ... if the question has parts): "
                "one line with the formula, one line substituting the values, then the result in bold "
                "with its unit, and at most one short sentence interpreting it. When three or more "
                "values are computed, put them in one table with columns Measure | Formula | Working | "
                "Result instead. If the question also asks for an explanation or recommendation, give it "
                "after the calculations as a few short bullet points. No introduction, no restating the "
                "question, no conclusion paragraph."
            )
        elif question.kind == "short_answer":
            shape = (
                "This is a structured question with a definite answer. State the answer first "
                "on its own line, then justify it in at most three sentences."
            )
        else:
            shape = (
                "This is an open-ended question. Answer it fully in structured Markdown: a short "
                "direct answer first, then the reasoning under headings or bullet points, covering "
                "the points an examiner would expect."
            )

        prompt = f"{context_block}{calc_block}QUESTION:\n{question.question}\n\n{shape}"

        response = self.client.chat.completions.create(
            model=self.provider.text_model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
        )
        content = (response.choices[0].message.content or "").strip()
        if not content:
            raise RuntimeError("empty answer")
        return content

    def answer_question(self, number, question):
        """Retrieve -> (calculate) -> answer one question. Returns (answer or None, hits)."""
        label = f"  Q{number}:" if number else " "
        log(f"{label} Detected question type: {KIND_LABELS[question.kind]}")

        query = " ".join([question.question] + question.options)[:1000]
        hits = self.retrieve([query], top_k=5)
        if hits:
            log(f"{label} Retrieved {len(hits)} passages (best {hits[0].score:.2f}) from "
                f"{', '.join(sorted({h.chunk.source for h in hits}))}")
        try:
            calc_block = self.calculate(question, label) if question.needs_calculation else ""
            if question.kind in MCQ_KINDS:
                answer = self.answer_mcq_checked(question, hits, calc_block, label)
                flag = " — UNCERTAIN, check this one" if answer.uncertain else ""
                log(f"{label} Answer: {'+'.join(answer.letters)} ({answer.confidence}){flag} — {answer.justification}")
                return answer, hits
            return self.answer_written_question(question, hits, calc_block), hits
        except providers.FatalProviderError:
            raise
        except Exception as e:
            self._check_fatal(e)
            log(f"{label} Error answering question: {e}")
            return None, hits

    def write_image_answers(self, name, results):
        """Markdown for a screenshot whose answers do not fit in a filename (or need explaining)."""
        many = len(results) > 1
        # A lone fill-in-the-blanks question: just the numbered answers, readable at a glance.
        if not many and results[0][0].kind == "fill_blank" and isinstance(results[0][1], str):
            return results[0][1].strip() + "\n"
        parts = [
            f"# {'Answers' if many else 'Answer'} for {name}\n\n"
            f"*{f'{len(results)} questions found. ' if many else ''}"
            f"Generated by {self.provider.label} with retrieval over {self.store.stats()}*\n"
        ]
        for i, (question, answer, hits) in enumerate(results, 1):
            title = f"Question {i}" if many else "Question"
            body = question.question
            if question.options:
                body += "\n\n" + "\n".join(f"- {o}" for o in question.options)
            if answer is None:
                answer_text = "*Could not be answered automatically.*"
            elif isinstance(answer, MCQResult):
                flag = " — **uncertain, check this one**" if answer.uncertain else ""
                answer_text = (f"**{', '.join(answer.letters)}** ({answer.confidence} confidence){flag}\n\n"
                               f"{answer.justification}")
                if answer.note:
                    answer_text += f"\n\n{answer.note}"
            else:
                answer_text = answer
            parts.append(
                f"\n---\n\n## {title}: {KIND_LABELS[question.kind]}\n\n{body}\n\n"
                f"### Answer\n\n{answer_text}{format_source_note(hits)}\n"
            )
        return "".join(parts)

    def process_image(self, entry, existing_paths):
        path, name = entry["path"], entry["name"]
        if already_answered_image(name):
            return

        parent = os.path.dirname(path)
        stem = urljoin_path(parent, os.path.splitext(name)[0]) if parent else os.path.splitext(name)[0]
        output_path = stem + IMAGE_SUFFIX
        # A written answer beside the image is how non-MCQ screenshots are marked done
        # (they keep their name, so there is no letter prefix to look for).
        if output_path in existing_paths or stem + LEGACY_IMAGE_SUFFIX in existing_paths:
            return
        if not self._due(path):
            return

        attempt = self._attempt(path)
        log(f"Processing new image: {path}" + (f" (attempt {attempt} of {MAX_ATTEMPTS})" if attempt > 1 else ""))

        def rename_to(new_name):
            new_path = urljoin_path(parent, new_name) if parent else new_name
            if rename_file(self.webdav_url, path, new_path, self.auth):
                log(f"  Renamed to {new_name}")
                return True
            log("  Rename failed.")
            return False

        def failed(reason):
            if self._fail(path, reason):
                rename_to(f"error-{name}")

        stream = download_file(self.webdav_url, path, self.auth)
        if not stream:
            return failed("could not download the image")
        data = stream.getvalue()
        if not looks_complete(name, data):
            return failed("the image looks incomplete (still uploading?)")

        log(f"  Asking {self.provider.label} to read the image...")
        try:
            questions = self.read_image_questions(data, name)
        except Exception as e:
            self._check_fatal(e)
            return failed(f"could not read the image ({e})")
        if not questions:
            return failed("no question could be read from the image")
        if len(questions) > 1:
            log(f"  Found {len(questions)} questions.")

        results = []
        for i, question in enumerate(questions, 1):
            answer, hits = self.answer_question(i if len(questions) > 1 else None, question)
            results.append((question, answer, hits))

        unanswered = sum(answer is None for _, answer, _ in results)
        if unanswered:
            final = attempt >= MAX_ATTEMPTS
            reason = (f"{unanswered} of {len(results)} questions could not be answered"
                      if len(results) > 1 else "the question could not be answered")
            if not final or unanswered == len(results):
                return failed(reason)
            # Last attempt and some answers exist: deliver those and say which failed.
            log(f"  {reason}; writing the answers that worked.")

        def upload_answers():
            log(f"  Uploading answer to {output_path}...")
            if upload_file(self.webdav_url, output_path, self.write_image_answers(name, results), self.auth):
                existing_paths.add(output_path)
                return True
            log("  Upload failed.")
            return False

        # Only answered MCQs: the letters fit in the filename. 'c-x', 'a+c-x', '1c_2a+d-x',
        # with '~' after any uncertain answer ('c~-x'), whose details go in the answer file.
        if all(isinstance(answer, MCQResult) for _, answer, _ in results):
            codes = ["+".join(a.letters) + ("~" if a.uncertain else "") for _, a, _ in results]
            prefix = codes[0] if len(codes) == 1 else "_".join(f"{i}{c}" for i, c in enumerate(codes, 1))
            if any(a.uncertain for _, a, _ in results):
                upload_answers()
            if rename_to(f"{prefix}-{name}"):
                self._succeeded(path)
            else:
                failed("could not rename the image")
            return

        # Anything else needs prose (or one question failed), which only fits in a file.
        if upload_answers():
            log("  Done!")
            self._succeeded(path)
        else:
            failed("could not upload the answer")

    def process_document(self, entry, existing_paths):
        path, name = entry["path"], entry["name"]
        parent = os.path.dirname(path)
        output_name = os.path.splitext(name)[0] + SUFFIX
        output_path = urljoin_path(parent, output_name) if parent else output_name

        # If the answer file already exists, this document is done.
        if output_path in existing_paths or not self._due(path):
            return

        attempt = self._attempt(path)
        log(f"Processing new file: {path}" + (f" (attempt {attempt} of {MAX_ATTEMPTS})" if attempt > 1 else ""))

        stream = download_file(self.webdav_url, path, self.auth)
        if not stream:
            self._fail(path, "could not download the file")
            return
        data = stream.getvalue()
        if not looks_complete(name, data):
            self._fail(path, "the file looks incomplete (still uploading?)")
            return

        text_content = extract_text(path, io.BytesIO(data))
        if text_content.startswith("Error reading"):
            return self._give_up(path, text_content)
        if not text_content.strip():
            return self._give_up(path, "No text could be extracted (scanned PDF, or empty)")

        # Retrieve per question rather than on the document as a whole.
        queries = rag.extract_queries(text_content)
        hits = self.retrieve(queries)
        if hits:
            sources = sorted({h.chunk.source for h in hits})
            log(f"  Retrieved {len(hits)} passages (best {hits[0].score:.2f}) from {', '.join(sources)}")
        else:
            log("  No relevant course material found; answering unaided.")

        log(f"  Asking {self.provider.label} (content {len(text_content)} chars, {len(queries)} retrieval queries)...")
        try:
            answers = self.generate_answers_from_text(text_content, hits)
        except Exception as e:
            self._check_fatal(e)
            self._fail(path, f"could not generate answers ({e})")
            return

        header = f"# Answers for {name}\n\n*Generated by {self.provider.label} with retrieval over {self.store.stats()}*\n\n---\n\n"

        log(f"  Uploading answers to {output_path}...")
        if upload_file(self.webdav_url, output_path, header + answers + format_source_note(hits), self.auth):
            log("  Done!")
            existing_paths.add(output_path)
            self._succeeded(path)
        else:
            self._fail(path, "could not upload the answers")

    def run_pass(self, existing_paths=None):
        """One sweep over the share: answer every unprocessed document and image."""
        entries = walk_files(self.webdav_url, self.auth)
        # Never treat the reference material, or our own output, as a question paper.
        workload = [e for e in entries if not self.kb_root_matches(e["path"]) and not is_answer_file(e["name"])]
        paths = {e["path"] for e in entries}
        if existing_paths is None:
            existing_paths = paths
        else:
            existing_paths |= paths

        for entry in workload:
            if self.stop_event.is_set():
                return
            lower = entry["name"].lower()
            if lower.endswith(IMG_EXTENSIONS):
                self.process_image(entry, existing_paths)
            elif lower.endswith(DOC_EXTENSIONS):
                self.process_document(entry, existing_paths)

    def run(self, once=False, index_only=False, force_reindex=False):
        """Blocking loop. Run it on its own thread; call stop() to end it."""
        _local.sink = self.log_sink
        CHECK_INTERVAL = 5 + random.random() * 5  # randomized to avoid collisions
        log("--- Nextcloud Folder Processing Bot (RAG) Started ---")
        log(f"Knowledge folder: '{self.subfolder or '/'}'")

        self.sync_knowledge_base(force=force_reindex)
        if index_only:
            return
        last_sync = time.time()

        while not self.stop_event.is_set():
            log("Checking for new files...")
            try:
                self.run_pass()
            except providers.FatalProviderError:
                raise
            except Exception as e:
                # One bad pass (a WebDAV hiccup, a parsing bug) must not kill the bot.
                log(f"Unexpected error while checking files: {e.__class__.__name__}: {e}")
            if once:
                return

            try:
                if self.reindex_requested.is_set():
                    self.reindex_requested.clear()
                    self.sync_knowledge_base(force=True)
                    last_sync = time.time()
                elif time.time() - last_sync > KB_SYNC_INTERVAL:
                    self.sync_knowledge_base()
                    last_sync = time.time()
            except Exception as e:
                last_sync = time.time()  # try again at the next interval, not every pass
                log(f"[rag] Knowledge base sync failed: {e.__class__.__name__}: {e}")

            self.stop_event.wait(CHECK_INTERVAL)
        log("Bot stopped.")
