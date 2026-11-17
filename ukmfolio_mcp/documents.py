"""Document resolution, download and text extraction for UKMFolio.

A "document" maps to a Moodle course module. Resolution depends on the module
type (verified live against UKMFolio):

  - resource: ``/mod/resource/view.php?id=<cmid>`` 303-redirects straight to the
              ``pluginfile.php`` file (PDF, etc.).
  - folder:   ``/mod/folder/view.php?id=<cmid>`` renders a page listing one
              ``pluginfile.php`` link per contained file.
  - url:      external link (no download).
  - page:     in-Moodle HTML content (extract page text).
  - book:     multi-chapter HTML (extract text of all chapters).

Text extraction supports PDF, DOCX, PPTX, XLSX, plain text and HTML. Unknown
binary types are downloaded but returned without extracted text.

Files can also be saved to a local directory (``prepare_download_dir`` +
``save_file``), streamed straight to disk under a sanitized filename, or
handed over as browser download links (``browser_download_url``).
"""

from __future__ import annotations

import io
import itertools
import os
import re
import secrets
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlparse

import requests

from . import images as images_mod
from .moodle import SessionExpired

_PLUGINFILE_RE = re.compile(r"https?://[^\s\"'<>\\]*?/pluginfile\.php/[^\s\"'<>\\]*")
_MAX_BYTES = 25 * 1024 * 1024  # 25 MB safety cap per file
_MAX_SAVE_BYTES = 500 * 1024 * 1024  # 500 MB cap per file saved to disk
_UNSAFE_CHARS_RE = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_MAX_NAME_BYTES = 200  # stay well under the usual 255-byte filename limit


# --- file resolution --------------------------------------------------------

def _filename_from_url(url: str) -> str:
    path = urlparse(url).path
    name = path.rsplit("/", 1)[-1]
    return unquote(name) or "file"


def _pluginfile_links(html: str, component: str | None = None) -> list[str]:
    """``pluginfile.php`` links in ``html``.

    With ``component`` (e.g. ``"mod_folder"``) keep only that module's own
    files — the page also links site logos, favicons and block images.
    """
    marker = f"/{component}/content/" if component else None
    seen: list[str] = []
    for m in _PLUGINFILE_RE.findall(html):
        link = m.split("&amp;")[0] if "&amp;" in m else m
        if marker and marker not in link:
            continue
        if link not in seen:
            seen.append(link)
    return seen


def _check_login_redirect(resp: requests.Response) -> None:
    if "/login/index.php" in resp.url:
        raise SessionExpired("notloggedin", "redirected to login page")


def resolve_files(session, base_url, cmid: int, module_type: str) -> dict:
    """Resolve a course-module cmid to its downloadable file URLs / page text.

    Returns a dict:
      {"type": <module_type>, "files": [{"filename","file_url"}...],
       "external_url": <str|None>, "page_text": <str|None>,
       "images": [...]}   # images embedded in page/book bodies
    """
    base_url = base_url.rstrip("/")
    result = {"type": module_type, "files": [], "external_url": None,
              "page_text": None, "images": []}

    if module_type == "resource":
        r = session.get(f"{base_url}/mod/resource/view.php",
                        params={"id": cmid}, allow_redirects=False, timeout=30)
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers["Location"]
            if "/login/" in loc:
                raise SessionExpired("notloggedin", "redirected to login page")
            result["files"].append(
                {"filename": _filename_from_url(loc), "file_url": loc})
        else:
            _check_login_redirect(r)
            for link in _pluginfile_links(r.text, "mod_resource"):
                result["files"].append(
                    {"filename": _filename_from_url(link), "file_url": link})

    elif module_type == "folder":
        r = session.get(f"{base_url}/mod/folder/view.php",
                        params={"id": cmid}, timeout=30)
        r.raise_for_status()
        _check_login_redirect(r)
        for link in _pluginfile_links(r.text, "mod_folder"):
            result["files"].append(
                {"filename": _filename_from_url(link), "file_url": link})

    elif module_type == "url":
        r = session.get(f"{base_url}/mod/url/view.php",
                        params={"id": cmid}, allow_redirects=False, timeout=30)
        if r.status_code in (301, 302, 303, 307, 308):
            result["external_url"] = r.headers.get("Location")
        else:
            _check_login_redirect(r)
            result["external_url"] = _url_module_link(r.text)

    elif module_type in ("page", "book"):
        view = "page" if module_type == "page" else "book"
        r = session.get(f"{base_url}/mod/{view}/view.php",
                        params={"id": cmid}, timeout=30)
        r.raise_for_status()
        _check_login_redirect(r)
        result["page_text"] = _extract_main_html_text(r.text)
        result["images"] = images_mod.extract_images(
            _main_html(r.text), base_url)

    return result


# --- download ---------------------------------------------------------------

def _response_meta(resp: requests.Response, file_url: str) -> tuple[str, str]:
    """``(filename, content_type)`` from a file response's headers."""
    content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip()

    filename = None
    disp = resp.headers.get("Content-Disposition", "")
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', disp)
    if m:
        filename = unquote(m.group(1).strip())
    if not filename:
        filename = _filename_from_url(file_url)
    return filename, content_type


def download_file(session, file_url: str) -> tuple[str, str, bytes]:
    """Download a file URL. Returns ``(filename, content_type, data)``."""
    r = session.get(file_url, stream=True, timeout=60)
    r.raise_for_status()
    _check_login_redirect(r)

    filename, content_type = _response_meta(r, file_url)

    chunks = bytearray()
    for chunk in r.iter_content(chunk_size=65536):
        chunks.extend(chunk)
        if len(chunks) > _MAX_BYTES:
            r.close()
            raise ValueError(
                f"File exceeds {_MAX_BYTES // (1024 * 1024)} MB cap: {filename}")
    return filename, content_type, bytes(chunks)


def browser_download_url(file_url: str) -> str:
    """``file_url`` with ``forcedownload=1`` so Moodle sends it as a download.

    The link needs the user's own Folio login in their browser.
    """
    u = urlparse(file_url)
    query = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True)
             if k != "forcedownload"]
    query.append(("forcedownload", "1"))
    return u._replace(query=urlencode(query)).geturl()


# --- save to disk -----------------------------------------------------------

def prepare_download_dir(download_dir) -> Path:
    """Validate ``download_dir`` and create it if missing.

    It must be an absolute path (the caller cannot know the server's working
    directory). An existing path must be a writable directory; a missing one
    is created only if its nearest existing ancestor is writable. Returns the
    resolved directory.
    """
    if download_dir is None or not str(download_dir).strip():
        raise ValueError(
            "download_dir is required: pass an absolute path to a directory "
            "on the machine running this MCP server, or set download_dir in "
            "config.json")
    path = Path(str(download_dir).strip()).expanduser()
    if not path.is_absolute():
        raise ValueError(
            f"download_dir must be an absolute path, got {str(download_dir)!r}")
    path = path.resolve()

    if path.exists():
        if not path.is_dir():
            raise NotADirectoryError(f"download_dir is not a directory: {path}")
    else:
        ancestor = path.parent
        while not ancestor.exists():
            ancestor = ancestor.parent
        if not ancestor.is_dir():
            raise NotADirectoryError(
                f"cannot create {path}: {ancestor} is not a directory")
        if not os.access(ancestor, os.W_OK | os.X_OK):
            raise PermissionError(
                f"cannot create {path}: no write permission on {ancestor}")
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise PermissionError(
                f"cannot create {path}: {e.strerror or e}") from e

    if not os.access(path, os.W_OK | os.X_OK):
        raise PermissionError(f"no write permission on download_dir: {path}")
    return path


def safe_filename(name: str) -> str:
    """Reduce a server-supplied filename to a single safe path component."""
    name = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = _UNSAFE_CHARS_RE.sub("_", name).strip().strip(".").strip()
    if not name:
        name = "file"
    stem, suffix = os.path.splitext(name)
    if len(suffix.encode()) > 20:
        stem, suffix = name, ""
    while len((stem + suffix).encode()) > _MAX_NAME_BYTES and stem:
        stem = stem[:-1]
    return (stem.rstrip() or "file") + suffix


def _unique_path(directory: Path, filename: str) -> Path:
    target = directory / filename
    if not target.exists() and not target.is_symlink():
        return target
    stem, suffix = os.path.splitext(filename)
    for i in itertools.count(1):
        target = directory / f"{stem} ({i}){suffix}"
        if not target.exists() and not target.is_symlink():
            return target


def save_file(session, file_url: str, directory: Path,
              overwrite: bool = False) -> dict:
    """Stream ``file_url`` into ``directory`` (from ``prepare_download_dir``).

    Writes to a hidden ``.part`` file first and renames it into place, so a
    failed download never leaves a truncated file. Without ``overwrite`` an existing
    name gets a `` (1)``, `` (2)``… suffix. Returns
    ``{"filename","path","content_type","size_bytes"}``.
    """
    r = session.get(file_url, stream=True, timeout=60)
    try:
        r.raise_for_status()
        _check_login_redirect(r)
        filename, content_type = _response_meta(r, file_url)

        name = safe_filename(filename)
        target = directory / name if overwrite else _unique_path(directory, name)
        if target.parent != directory:  # defence in depth; name has no separators
            raise ValueError(f"refusing to write outside download_dir: {target}")
        if target.is_dir():
            raise IsADirectoryError(f"a directory already exists at {target}")

        # O_EXCL: create a fresh file, never follow a planted symlink.
        part = directory / f".{target.name}.{secrets.token_hex(4)}.part"
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        size = 0
        try:
            with os.fdopen(fd, "wb") as fh:
                for chunk in r.iter_content(chunk_size=65536):
                    size += len(chunk)
                    if size > _MAX_SAVE_BYTES:
                        raise ValueError(
                            f"File exceeds {_MAX_SAVE_BYTES // (1024 * 1024)} "
                            f"MB cap: {filename}")
                    fh.write(chunk)
            os.replace(part, target)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
    finally:
        r.close()

    return {"filename": target.name, "path": str(target),
            "content_type": content_type, "size_bytes": size}


# --- text extraction --------------------------------------------------------

def _ext(filename: str) -> str:
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def extract_text(filename: str, content_type: str, data: bytes) -> str | None:
    """Extract plain text from a downloaded file, or None if unsupported."""
    ext = _ext(filename)
    ct = (content_type or "").lower()

    try:
        if ext == "pdf" or "pdf" in ct:
            return _extract_pdf(data)
        if ext == "docx" or "wordprocessingml" in ct:
            return _extract_docx(data)
        if ext == "pptx" or "presentationml" in ct:
            return _extract_pptx(data)
        if ext == "xlsx" or "spreadsheetml" in ct:
            return _extract_xlsx(data)
        if ext in ("txt", "md", "csv", "log", "json", "xml") or ct.startswith("text/plain"):
            return data.decode("utf-8", errors="replace")
        if ext in ("html", "htm") or "html" in ct:
            return _extract_main_html_text(data.decode("utf-8", errors="replace"))
    except Exception as e:  # extraction is best-effort
        return f"[text extraction failed: {type(e).__name__}: {e}]"

    return None


def _extract_pdf(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    parts = []
    for page in reader.pages:
        parts.append(page.extract_text() or "")
    return "\n\n".join(parts).strip()


def _extract_docx(data: bytes) -> str:
    import docx

    doc = docx.Document(io.BytesIO(data))
    parts = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            parts.append("\t".join(cell.text for cell in row.cells))
    return "\n".join(parts).strip()


def _extract_pptx(data: bytes) -> str:
    from pptx import Presentation

    prs = Presentation(io.BytesIO(data))
    parts = []
    for i, slide in enumerate(prs.slides, 1):
        slide_parts = [f"--- Slide {i} ---"]
        for shape in slide.shapes:
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    text = "".join(run.text for run in para.runs)
                    if text.strip():
                        slide_parts.append(text)
        parts.append("\n".join(slide_parts))
    return "\n\n".join(parts).strip()


def _extract_xlsx(data: bytes) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    parts = []
    for ws in wb.worksheets:
        parts.append(f"--- Sheet: {ws.title} ---")
        for row in ws.iter_rows(values_only=True):
            cells = ["" if v is None else str(v) for v in row]
            if any(cells):
                parts.append("\t".join(cells))
    wb.close()
    return "\n".join(parts).strip()


def _main_element(html: str):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "nav", "header", "footer"]):
        tag.decompose()
    return (soup.find(attrs={"role": "main"})
            or soup.find(id="region-main")
            or soup.body
            or soup)


def _url_module_link(html: str) -> str | None:
    """External link from a url module page that did not redirect.

    Moodle renders ``<div class="urlworkaround">Click on <a href="...">name</a>
    to open the resource.</div>``; popup display mode uses ``window.open``.
    """
    from bs4 import BeautifulSoup

    a = BeautifulSoup(html, "lxml").select_one(".urlworkaround a[href]")
    if a:
        return a["href"]
    m = re.search(r'window\.open\(["\']([^"\']+)["\']', html)
    return m.group(1) if m else None


def _main_html(html: str) -> str:
    return str(_main_element(html))


def _extract_main_html_text(html: str) -> str:
    return _main_element(html).get_text("\n", strip=True)
