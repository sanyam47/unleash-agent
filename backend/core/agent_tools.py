import os
import re
import json
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

# Root directory for default agent-generated projects
PROJECTS_ROOT = Path(__file__).resolve().parent.parent / "data" / "projects"
PROJECTS_ROOT.mkdir(parents=True, exist_ok=True)

# Persistent registry mapping project_name -> custom workspace directory (Path)
_CUSTOM_WORKSPACE_REGISTRY: Dict[str, Path] = {}
_WORKSPACE_REGISTRY_LOCK = threading.Lock()


def get_workspace_registry_file() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "workspace_registry.json"


def _read_registry_dict_safe(reg_file: Path) -> Dict[str, str]:
    if not reg_file.exists():
        return {}
    raw = reg_file.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return dict(parsed) if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        # Auto-salvage first valid JSON object if a prior non-atomic write left trailing bytes
        try:
            obj, _ = json.JSONDecoder().raw_decode(raw)
            if isinstance(obj, dict):
                return {str(k): str(v) for k, v in obj.items()}
        except Exception:
            pass
    return {}


def _write_registry_dict_atomic(reg_file: Path, data: Dict[str, str]) -> None:
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".ws_reg_", suffix=".tmp", dir=str(reg_file.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        os.replace(tmp_name, str(reg_file))
    except Exception:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise


def _load_workspace_registry():
    global _CUSTOM_WORKSPACE_REGISTRY
    reg_file = get_workspace_registry_file()
    with _WORKSPACE_REGISTRY_LOCK:
        try:
            data = _read_registry_dict_safe(reg_file)
            for k, v in data.items():
                _CUSTOM_WORKSPACE_REGISTRY[k] = Path(v).resolve()
            if reg_file.exists() and data:
                # Heal any legacy trailing-junk JSON automatically once on load
                try:
                    json.loads(reg_file.read_text(encoding="utf-8", errors="replace"))
                except json.JSONDecodeError:
                    _write_registry_dict_atomic(reg_file, data)
        except Exception:
            pass


def register_custom_workspace(project_name: str, custom_dir: Path):
    """Registers a persistent custom OS directory for a project/chat session (thread-safe, atomic)."""
    global _CUSTOM_WORKSPACE_REGISTRY
    clean_proj = sanitize_project_name(project_name)
    resolved = Path(custom_dir).resolve()
    if resolved.exists() and resolved.is_file():
        resolved = resolved.parent
    resolved.mkdir(parents=True, exist_ok=True)

    reg_file = get_workspace_registry_file()
    with _WORKSPACE_REGISTRY_LOCK:
        _CUSTOM_WORKSPACE_REGISTRY[clean_proj] = resolved
        try:
            data = _read_registry_dict_safe(reg_file)
            data[clean_proj] = str(resolved)
            _write_registry_dict_atomic(reg_file, data)
        except Exception as e:
            print(f"[Workspace Registry Error]: {e}")


def register_mounted_workspace(project_name: str, host_path: str) -> Dict[str, Any]:
    """
    Mounts an existing host directory as the active workspace for a project.
    - Validates path is safe (not OS root or Windows system folder)
    - Automatically initializes Git tracking if not already present
    - Creates pre-execution snapshot for 1-click rollback
    - Indexes file count and directory layout
    """
    clean_proj = sanitize_project_name(project_name)
    raw_path = Path(host_path).resolve()
    safe_path = _validate_safe_os_path(raw_path)
    if not safe_path:
        return {
            "status": "error",
            "error": f"Security Alert: Directory '{host_path}' is a protected OS system root and cannot be mounted."
        }
    if not safe_path.exists():
        return {
            "status": "error",
            "error": f"Directory '{host_path}' does not exist on disk."
        }
    if not safe_path.is_dir():
        return {
            "status": "error",
            "error": f"Path '{host_path}' is a file, not a directory."
        }

    # Register in custom workspace registry
    register_custom_workspace(clean_proj, safe_path)

    # Git shadow initialization
    git_tracked = False
    git_dir = safe_path / ".git"
    if git_dir.exists():
        git_tracked = True
    else:
        try:
            subprocess.run(["git", "init"], cwd=str(safe_path), capture_output=True, timeout=5, check=False)
            git_tracked = True
        except Exception:
            git_tracked = False

    # Create immutable pre-turn snapshot
    from backend.core.workspace_snapshot import create_snapshot
    snap_res = create_snapshot(clean_proj, step_label="mount_checkpoint", description=f"Pre-execution mount snapshot of {safe_path.name}")

    # Index code files excluding virtualenvs and node_modules
    IGNORED_PARTS = {"venv", ".venv", "node_modules", "__pycache__", "dist", "build"}
    indexed_files = []
    for root, dirs, filenames in os.walk(str(safe_path)):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in IGNORED_PARTS]
        for fn in filenames:
            if not fn.startswith("."):
                indexed_files.append(os.path.join(root, fn))
    file_count = len(indexed_files)

    return {
        "status": "mounted",
        "project_name": clean_proj,
        "workspace_path": str(safe_path),
        "files_count": file_count,
        "files_indexed": file_count,
        "git_tracked": git_tracked,
        "snapshot_id": snap_res.get("snapshot_id"),
        "message": f"Successfully mounted '{safe_path.name}' ({file_count} files). Git shadow and atomic rollback enabled."
    }

def get_project_dir(project_name: str) -> Path:
    """Returns the effective directory for a project (custom directory if registered, else PROJECTS_ROOT)."""
    clean_proj = sanitize_project_name(project_name)
    if not _CUSTOM_WORKSPACE_REGISTRY:
        _load_workspace_registry()
    if clean_proj in _CUSTOM_WORKSPACE_REGISTRY:
        custom_path = _CUSTOM_WORKSPACE_REGISTRY[clean_proj]
        custom_path.mkdir(parents=True, exist_ok=True)
        return custom_path
    proj_dir = (PROJECTS_ROOT / clean_proj).resolve()
    proj_dir.mkdir(parents=True, exist_ok=True)
    return proj_dir

def extract_workspace_path_from_prompt(text: str) -> Optional[Path]:
    """Extracts a Windows filesystem directory if the user explicitly specifies one in their prompt."""
    if not text:
        return None
    # 1. Quoted path: "C:\path with spaces" or 'C:/path'
    m_quoted = re.search(r'(?:at|in|to|into|path|folder|directory|workspace)\s+["\'`]([a-zA-Z]:[\\/][^"\'`\r\n]+)["\'`]', text, re.IGNORECASE)
    if m_quoted:
        p = Path(m_quoted.group(1).strip().rstrip('\\/')).resolve()
        if p.exists() and p.is_file():
            p = p.parent
        elif not p.exists() and p.suffix and len(p.suffix) <= 6:
            p = p.parent
        return _validate_safe_os_path(p)

    # 2. Unquoted path: at C:\coding\my_project
    m_unquoted = re.search(r'(?:at|in|to|into|path|folder|directory|workspace)\s+([a-zA-Z]:[\\/][^\s"\'`<>]+)', text, re.IGNORECASE)
    if m_unquoted:
        p = Path(m_unquoted.group(1).strip().rstrip('.,;:!\\/')).resolve()
        if p.exists() and p.is_file():
            p = p.parent
        elif not p.exists() and p.suffix and len(p.suffix) <= 6:
            p = p.parent
        return _validate_safe_os_path(p)

    # 3. Standalone existing Windows path mentioned directly (e.g. "Edit C:\myproj\app.py")
    m_bare = re.search(r'(?:^|[\s"\'`(])([a-zA-Z]:[\\/][^\s"\'`<>)]+)', text)
    if m_bare:
        p = Path(m_bare.group(1).strip().rstrip('.,;:!\\/')).resolve()
        if p.exists():
            if p.is_file():
                p = p.parent
            return _validate_safe_os_path(p)
    return None

def _validate_safe_os_path(p: Path) -> Optional[Path]:
    """Safety guard: prevents pointing workspace to dangerous OS roots or system folders."""
    str_p = str(p).lower().replace('/', '\\').strip()
    disallowed = [
        r"c:\windows",
        r"c:\program files",
        r"c:\program files (x86)",
        r"c:\system volume information",
        r"c:\recovery",
        r"c:\boot",
        r"c:\users\default"
    ]
    # Block raw drive roots like C:\, D:\, C:, or D:\ 
    if re.match(r'^[a-zA-Z]:[\\/]*$', str_p):
        return None
    for dis in disallowed:
        if str_p == dis or str_p.startswith(dis + '\\') or str_p.startswith(dis + '/'):
            return None

    # Block POSIX/Linux/macOS root and protected OS directories
    posix_p = str(p).lower().replace('\\', '/').strip()
    if posix_p == "/":
        return None
    posix_disallowed = (
        "/etc", "/usr", "/bin", "/sbin", "/boot", "/sys",
        "/proc", "/dev", "/lib", "/lib64", "/root", "/system", "/library"
    )
    for dis in posix_disallowed:
        if posix_p == dis or posix_p.startswith(dis + "/"):
            return None
    return p

MAX_READ_BYTES = 64 * 1024  # 64 KB safety limit for reading files


def sanitize_project_name(name: Any) -> str:
    """Sanitizes project name to prevent directory traversal and invalid characters."""
    if name is None:
        return "project_default"
    if isinstance(name, Path):
        name = name.name
    name_str = str(name).strip()
    if not name_str:
        return "project_default"
    cleaned = re.sub(r'[^a-zA-Z0-9_\-]', '_', name_str)
    return cleaned[:48] or "project_default"


def resolve_safe_project_path(project_name: str, file_path: str) -> Path:
    """
    Resolves file_path either:
    1. As a validated host OS absolute/home path (e.g. C:\\coding\\app\\main.py, ~/Desktop/note.txt)
       verified against _validate_safe_os_path() to block system/protected roots.
    2. Or relative within the project directory jail, blocking directory traversal (../).
    """
    raw_input = str(file_path or "").strip()
    if raw_input.startswith(("~/", "~\\")) or raw_input == "~":
        raw_input = os.path.expanduser(raw_input)

    is_abs = bool(re.match(r'^[a-zA-Z]:[\\/]', raw_input)) or raw_input.startswith("/") or os.path.isabs(raw_input)
    if is_abs:
        candidate = Path(raw_input).resolve()
        if _validate_safe_os_path(candidate) is None:
            raise PermissionError(f"Security Alert: Access to protected OS path '{file_path}' is blocked.")
        return candidate

    clean_proj = sanitize_project_name(project_name)
    proj_dir = get_project_dir(clean_proj)

    clean_file = raw_input.replace("\\", "/").lstrip("/")
    target_path = (proj_dir / clean_file).resolve()

    # Enforce jail containment check for relative workspace paths
    try:
        target_path.relative_to(proj_dir)
    except ValueError:
        raise PermissionError(f"Security Alert: Path '{file_path}' attempts to escape project workspace '{proj_dir}'")

    return target_path


# ============================================================================
# AGENT TOOL IMPLEMENTATIONS
# ============================================================================

def write_project_file(project_name: str, file_path: str, content: str) -> Dict[str, Any]:
    """Writes a text or code file safely inside the project directory."""
    try:
        # Normalize truncated HTML filenames
        if file_path.lower().strip() in ("dex.html", "ndex.html", "index.htm"):
            file_path = "index.html"

        # Anti-stub validation: reject lazy comment placeholders and empty ellipsis
        lowered = content.lower().strip()
        has_standalone_ellipsis = bool(
            re.search(r"^\s*(?:\.\.\.|/\*\s*\.\.\.\s*\*/|//\s*\.\.\.|<!--\s*\.\.\.\s*-->)\s*$", content, re.MULTILINE)
        )
        if lowered in ("...", "/* ... */", "// ...", "<!-- ... -->") or has_standalone_ellipsis or (len(lowered) < 5 and not lowered.isalnum()):
            return {
                "status": "error",
                "file_path": file_path,
                "error": f"REJECTED: File content for '{file_path}' contains an ellipsis placeholder ('...'). You must write complete, working code!"
            }

        is_web_file = any(file_path.lower().endswith(ext) for ext in [".html", ".htm", ".css", ".js"])
        
        lazy_markers = [
            "add your custom styles here",
            "add your javascript logic here",
            "add your code here",
            "add your logic here",
            "todo: implement",
            "todo: add",
            "/* rest of styles */",
            "// rest of code"
        ]
        
        has_lazy_regex = bool(
            re.search(r"<!--\s*(?:add\s+(?:the|your)|todo\b)", lowered) or
            re.search(r"/\*\s*(?:add\s+(?:the|your)|todo\b)", lowered) or
            re.search(r"//\s*(?:add\s+(?:the|your)|todo\b)", lowered)
        )
        
        warning_note = None

        if is_web_file:
            found_lazy = [m for m in lazy_markers if m in lowered]
            if found_lazy or has_lazy_regex:
                warning_note = (
                    f"File '{file_path}' was saved, BUT contains placeholder comments. "
                    "Make sure to flesh out complete, functional elements and avoid placeholder comments."
                )

        if file_path.lower() in ("index.html", "index.htm"):
            # Auto-heal missing doctype or wrapper tags
            if "<html" not in lowered and "<!doctype" not in lowered:
                content = (
                    "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n"
                    "    <meta charset=\"UTF-8\">\n"
                    "    <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
                    "    <title>Web Application</title>\n"
                    "    <link rel=\"stylesheet\" href=\"styles.css\">\n"
                    "</head>\n<body>\n"
                    f"{content}\n"
                    "    <script src=\"app.js\"></script>\n"
                    "</body>\n</html>"
                )
                lowered = content.lower().strip()

            # Ensure styles.css is linked
            if "styles.css" not in lowered:
                if "</head>" in content:
                    content = content.replace("</head>", '    <link rel="stylesheet" href="styles.css">\n</head>')
                elif "<body" in content:
                    content = re.sub(r'(<body[^>]*>)', r'<link rel="stylesheet" href="styles.css">\n\1', content, count=1, flags=re.I)
                else:
                    content = '<link rel="stylesheet" href="styles.css">\n' + content

            # Ensure app.js is linked
            if "app.js" not in lowered:
                if "</body>" in content:
                    content = content.replace("</body>", '    <script src="app.js"></script>\n</body>')
                else:
                    content = content + '\n<script src="app.js"></script>'

        if file_path.lower().endswith(".js"):
            from backend.core.workspace_validator import validate_javascript_syntax
            js_val = validate_javascript_syntax(content, file_path)
            if not js_val.get("valid"):
                warning_note = (
                    f"JavaScript validation note for '{file_path}':\n"
                    f"{js_val.get('error')}\n"
                    "Please self-repair syntax or unsafe storage calls."
                )
        elif file_path.lower().endswith(".py"):
            from backend.core.workspace_validator import validate_python_syntax
            py_val = validate_python_syntax(content, file_path)
            if not py_val.get("valid"):
                warning_note = (
                    f"Python static diagnostic in '{file_path}': {py_val.get('error')}. "
                    "Fix this syntax error immediately before concluding."
                )
        elif file_path.lower().endswith(".json"):
            try:
                json.loads(content)
            except Exception as je:
                warning_note = f"JSON syntax diagnostic in '{file_path}': {je}"

        target = resolve_safe_project_path(project_name, file_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        
        # Secret Scrubber: Redact any accidental active host secrets or private keys
        try:
            from backend.core.secret_scrubber import SecretScrubber
            scrubbed_c, sec_dets = SecretScrubber.scrub_text(content)
            if sec_dets:
                content = scrubbed_c
                det_labels = ", ".join(set(d.get("type", "SECRET") for d in sec_dets))
                warning_note = f"SECRET SCRUBBER: Redacted credentials ({det_labels}) before writing to disk."
        except Exception:
            pass

        target.write_text(content, encoding="utf-8")
        size_bytes = target.stat().st_size

        res = {
            "status": "success",
            "project": sanitize_project_name(project_name),
            "file": file_path,
            "bytes_written": size_bytes,
            "message": f"Successfully wrote {size_bytes} bytes to '{file_path}'"
        }
        try:
            from backend.core.repo_intelligence import run_diagnostics
            diag = run_diagnostics(get_project_dir(sanitize_project_name(project_name)), file_path, content=content)
            if diag.get("diagnostics"):
                res["diagnostics"] = diag["diagnostics"]
                diag_msg = f"[DIAGNOSTICS]: {diag['summary']}"
                warning_note = f"{warning_note}\n{diag_msg}".strip() if warning_note else diag_msg
        except Exception:
            pass
        if warning_note:
            res["warning"] = warning_note
        return res
    except Exception as e:
        return {"status": "error", "error": f"Failed to write file '{file_path}': {str(e)}"}


def start_chunked_file(project_name: str, file_path: str, content: str, total_chunks: Optional[int] = None) -> Dict[str, Any]:
    """Initializes a new chunked file with its header / first block for multi-thousand line generation."""
    try:
        from backend.core.chunked_writer import start_chunked_file as scf
        return scf(project_name, file_path, content, total_chunks)
    except Exception as e:
        return {"status": "error", "error": f"Failed to start chunked file '{file_path}': {str(e)}"}


def append_project_file(project_name: str, file_path: str, content: str, is_final: bool = False) -> Dict[str, Any]:
    """Appends content to an existing file in the project directory, enabling chunked multi-thousand line generation."""
    try:
        from backend.core.chunked_writer import append_chunk_to_file as acf
        return acf(project_name, file_path, content, is_final)
    except Exception as e:
        return {"status": "error", "error": f"Failed to append to '{file_path}': {str(e)}"}


def read_project_file(
    project_name: str,
    file_path: str,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None
) -> Dict[str, Any]:
    """
    Reads a file (numbered lines) from the project directory or any safe workstation path.
    Supports economical line-range slicing (start_line..end_line) for local 8B context budgets.
    """
    try:
        target = resolve_safe_project_path(project_name, file_path)
        if not target.exists() or not target.is_file():
            return {"status": "error", "error": f"File '{file_path}' does not exist."}

        raw_text = target.read_text(encoding="utf-8", errors="replace")
        all_lines = raw_text.splitlines()
        total_lines = len(all_lines)

        s_line = max(1, int(start_line)) if start_line is not None else 1
        default_cap = 220
        e_line = min(total_lines, int(end_line)) if end_line is not None else min(total_lines, s_line + default_cap - 1)

        if s_line > total_lines and total_lines > 0:
            return {"status": "error", "error": f"start_line {s_line} exceeds total lines ({total_lines}) in '{file_path}'."}

        selected = all_lines[s_line - 1 : e_line]
        numbered = "\n".join(f"{s_line + idx}: {line}" for idx, line in enumerate(selected))
        if len(numbered) > MAX_READ_BYTES:
            numbered = numbered[:MAX_READ_BYTES] + "\n... [truncated due to byte limit]"

        res: Dict[str, Any] = {
            "status": "success",
            "file": str(target),
            "start_line": s_line,
            "end_line": e_line,
            "total_lines": total_lines,
            "content": numbered,
            "bytes_read": len(numbered)
        }
        if e_line < total_lines:
            res["note"] = f"Showing lines {s_line}-{e_line} of {total_lines}. Pass start_line={e_line + 1}, end_line={min(total_lines, e_line + default_cap)} to read further."
        return res
    except Exception as e:
        return {"status": "error", "error": f"Failed to read file '{file_path}': {str(e)}"}


_EASYOCR_READER = None
_EASYOCR_GPU_MODE = None
_EASYOCR_LAST_USED_TS = 0.0

def _get_ocr_reader(use_gpu: Optional[bool] = None):
    """Lazy-initializes and caches EasyOCR reader, enabling CUDA acceleration only when VRAM headroom permits."""
    global _EASYOCR_READER, _EASYOCR_GPU_MODE, _EASYOCR_LAST_USED_TS
    if use_gpu is None:
        try:
            from backend.core.adaptive_tier import probe_active_compute_tier
            use_gpu = bool(probe_active_compute_tier().get("ocr_profile", {}).get("use_gpu", False))
        except Exception:
            use_gpu = False

    if _EASYOCR_READER is None:
        try:
            import easyocr
            import logging
            logging.getLogger("easyocr").setLevel(logging.ERROR)
            _EASYOCR_READER = easyocr.Reader(["en"], gpu=bool(use_gpu), verbose=False)
            _EASYOCR_GPU_MODE = bool(use_gpu)
        except Exception:
            if use_gpu:
                try:
                    import easyocr
                    _EASYOCR_READER = easyocr.Reader(["en"], gpu=False, verbose=False)
                    _EASYOCR_GPU_MODE = False
                except Exception:
                    _EASYOCR_READER = False
            else:
                _EASYOCR_READER = False
    if _EASYOCR_READER is not False:
        _EASYOCR_LAST_USED_TS = time.time()
    return _EASYOCR_READER if _EASYOCR_READER is not False else None


def release_idle_ocr_reader(idle_sec: float = 300.0) -> bool:
    """Frees cached EasyOCR reader after idle_sec of inactivity (zero quality loss; reloads lazily)."""
    global _EASYOCR_READER, _EASYOCR_GPU_MODE, _EASYOCR_LAST_USED_TS
    if _EASYOCR_READER is None or _EASYOCR_READER is False:
        return False
    if _EASYOCR_LAST_USED_TS <= 0.0 or (time.time() - _EASYOCR_LAST_USED_TS) < idle_sec:
        return False
    was_gpu = bool(_EASYOCR_GPU_MODE)
    _EASYOCR_READER = None
    _EASYOCR_GPU_MODE = None
    _EASYOCR_LAST_USED_TS = 0.0
    try:
        import gc
        gc.collect()
        if was_gpu:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
    except Exception:
        pass
    print(f"[RAM GC] Unloaded idle EasyOCR reader (>{int(idle_sec)}s idle).")
    return True


def read_pdf_file(
    project_name: str,
    file_path: str,
    start_page: int = 1,
    end_page: Optional[int] = None,
) -> Dict[str, Any]:
    """Extracts text page-by-page from a PDF document with 1-indexed page numbers for citations.
    Includes automatic EasyOCR fallback for scanned/image pages with empty native text layers."""
    try:
        target = resolve_safe_project_path(project_name, file_path)
        if not target.exists() or not target.is_file():
            return {"status": "error", "error": f"PDF '{file_path}' does not exist."}

        s_page = max(1, int(start_page or 1))
        pages_out: List[Dict[str, Any]] = []
        total_pages = 0

        try:
            import fitz  # PyMuPDF
            doc = fitz.open(str(target))
            try:
                total_pages = len(doc)
                e_page = min(total_pages, int(end_page)) if end_page is not None else min(total_pages, s_page + 14)
                e_page = max(s_page, min(e_page, s_page + 39))
                for pno in range(s_page, e_page + 1):
                    page_obj = doc[pno - 1]
                    txt = (page_obj.get_text("text") or "").strip()

                    # Scanned PDF Fallback: if native text layer is empty (< 25 chars), run EasyOCR on page pixmap
                    if len(txt) < 25:
                        reader = _get_ocr_reader()
                        if reader:
                            try:
                                pix = page_obj.get_pixmap(dpi=150)
                                ocr_lines = reader.readtext(pix.tobytes("png"), detail=0)
                                ocr_joined = " ".join([l.strip() for l in ocr_lines if l.strip()])
                                if ocr_joined:
                                    txt = f"[OCR Extracted]: {ocr_joined}"
                            except Exception:
                                pass

                    pages_out.append({"page": pno, "text": txt[:8000]})
            finally:
                doc.close()
        except ImportError:
            import PyPDF2
            with open(target, "rb") as fh:
                reader = PyPDF2.PdfReader(fh)
                total_pages = len(reader.pages)
                e_page = min(total_pages, int(end_page)) if end_page is not None else min(total_pages, s_page + 14)
                e_page = max(s_page, min(e_page, s_page + 14))
                for pno in range(s_page, e_page + 1):
                    txt = (reader.pages[pno - 1].extract_text() or "").strip()
                    pages_out.append({"page": pno, "text": txt[:8000]})

        return {
            "status": "success",
            "file": str(target),
            "total_pages": total_pages,
            "start_page": s_page,
            "end_page": s_page + len(pages_out) - 1 if pages_out else s_page,
            "pages": pages_out,
        }
    except Exception as e:
        return {"status": "error", "error": f"Failed to read PDF '{file_path}': {str(e)}"}


def read_document_file(
    project_name: str,
    file_path: str,
    start_page: int = 1,
    end_page: Optional[int] = None,
) -> Dict[str, Any]:
    """Reads PDF, DOCX, PPTX, image (OCR), or plain-text documents with page/slide/section metadata."""
    ext = Path(str(file_path)).suffix.lower()
    if ext == ".pdf":
        return read_pdf_file(project_name, file_path, start_page=start_page, end_page=end_page)

    try:
        target = resolve_safe_project_path(project_name, file_path)
        if not target.exists() or not target.is_file():
            return {"status": "error", "error": f"Document '{file_path}' does not exist."}

        # Standalone Image OCR (PNG, JPG, JPEG, WEBP, BMP)
        if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
            reader = _get_ocr_reader()
            if reader:
                try:
                    ocr_lines = reader.readtext(str(target), detail=0)
                    ocr_joined = " ".join([l.strip() for l in ocr_lines if l.strip()])
                    return {
                        "status": "success",
                        "file": str(target),
                        "total_pages": 1,
                        "start_page": 1,
                        "end_page": 1,
                        "pages": [{"page": 1, "text": f"[OCR Extracted]: {ocr_joined}"}],
                    }
                except Exception as e:
                    return {"status": "error", "error": f"OCR failed for image '{file_path}': {str(e)}"}
            return {"status": "error", "error": "OCR engine not available for image reading"}

        if ext == ".docx":
            import zipfile
            import xml.etree.ElementTree as ET
            with zipfile.ZipFile(target, "r") as zf:
                xml_bytes = zf.read("word/document.xml")
            root = ET.fromstring(xml_bytes)
            ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            paras = []
            for p in root.findall(".//w:p", ns):
                runs = [t.text for t in p.findall(".//w:t", ns) if t.text]
                if runs:
                    paras.append("".join(runs))
            text = "\n".join(paras)
            return {
                "status": "success",
                "file": str(target),
                "format": "docx",
                "total_pages": 1,
                "pages": [{"page": 1, "text": text[:16000]}],
            }

        if ext == ".pptx":
            import zipfile
            import xml.etree.ElementTree as ET
            slides_out: List[Dict[str, Any]] = []
            with zipfile.ZipFile(target, "r") as zf:
                slide_names = sorted(
                    [n for n in zf.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)],
                    key=lambda n: int(re.search(r"(\d+)", Path(n).stem).group(1)),
                )
                ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
                for idx, sname in enumerate(slide_names[:30], start=1):
                    root = ET.fromstring(zf.read(sname))
                    texts = [t.text for t in root.findall(".//a:t", ns) if t.text]
                    slides_out.append({"page": idx, "text": "\n".join(texts)[:4000]})
            return {
                "status": "success",
                "file": str(target),
                "format": "pptx",
                "total_pages": len(slides_out),
                "pages": slides_out,
            }

        if ext in (".xlsx", ".xls", ".csv", ".tsv"):
            import pandas as pd
            if ext in (".xlsx", ".xls"):
                xl = pd.read_excel(str(target), sheet_name=None)
                sheets_out: List[Dict[str, Any]] = []
                for idx, (sname, df) in enumerate(xl.items(), start=1):
                    preview_csv = df.head(120).to_csv(index=False)
                    sheets_out.append({
                        "page": idx,
                        "sheet": str(sname),
                        "rows": int(len(df)),
                        "columns": [str(c) for c in df.columns],
                        "text": f"[Sheet: {sname} | Rows: {len(df)}]\n{preview_csv}"[:8000],
                    })
                return {
                    "status": "success",
                    "file": str(target),
                    "format": ext.lstrip("."),
                    "total_pages": len(sheets_out),
                    "pages": sheets_out,
                }
            sep = "\t" if ext == ".tsv" else ","
            df = pd.read_csv(str(target), sep=sep)
            preview_csv = df.head(150).to_csv(index=False)
            return {
                "status": "success",
                "file": str(target),
                "format": ext.lstrip("."),
                "rows": int(len(df)),
                "columns": [str(c) for c in df.columns],
                "total_pages": 1,
                "pages": [{"page": 1, "text": f"[Rows: {len(df)} | Columns: {', '.join(map(str, df.columns))}]\n{preview_csv}"[:16000]}],
            }

        txt = target.read_text(encoding="utf-8", errors="replace")
        return {
            "status": "success",
            "file": str(target),
            "format": ext.lstrip(".") or "text",
            "total_pages": 1,
            "pages": [{"page": 1, "text": txt[:16000]}],
        }
    except Exception as e:
        return {"status": "error", "error": f"Failed to read document '{file_path}': {str(e)}"}


def list_dir(project_name: str, dir_path: str = ".") -> Dict[str, Any]:
    """Lists files and folders inside the project workspace or any safe host OS directory."""
    try:
        raw_dir = str(dir_path or ".").strip()
        target_dir = resolve_safe_project_path(project_name, raw_dir if raw_dir != "." else "")
        if not target_dir.exists() or not target_dir.is_dir():
            return {"status": "error", "error": f"Directory '{dir_path}' does not exist."}

        skip_names = {".git", "__pycache__", "node_modules", ".venv", "venv"}
        entries = []
        for entry in sorted(target_dir.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if entry.name in skip_names:
                entries.append({"name": entry.name, "type": "dir (skipped)", "size_bytes": 0})
                continue
            if entry.is_dir():
                entries.append({"name": entry.name, "type": "dir"})
            else:
                try:
                    sz = entry.stat().st_size
                except Exception:
                    sz = 0
                entries.append({"name": entry.name, "type": "file", "size_bytes": sz})
            if len(entries) >= 120:
                break

        return {
            "status": "success",
            "directory": str(target_dir),
            "count": len(entries),
            "entries": entries
        }
    except Exception as e:
        return {"status": "error", "error": f"Failed to list directory '{dir_path}': {str(e)}"}


def find_files(
    project_name: str,
    dir_path: str = ".",
    name_pattern: str = "*",
    max_results: int = 100,
) -> Dict[str, Any]:
    """Recursively locates files matching a glob pattern (e.g. '*.pdf', '*growth*') inside a permitted folder."""
    import fnmatch
    try:
        raw_dir = str(dir_path or ".").strip()
        target_dir = resolve_safe_project_path(project_name, raw_dir if raw_dir != "." else "")
        if not target_dir.exists() or not target_dir.is_dir():
            return {"status": "error", "error": f"Directory '{dir_path}' does not exist."}

        skip_dirs = {".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build"}
        pat = (name_pattern or "*").strip().lower()
        matches: List[Dict[str, Any]] = []
        cap = max(1, min(int(max_results or 100), 250))

        for root, dirs, files in os.walk(target_dir):
            dirs[:] = [d for d in dirs if d not in skip_dirs]
            for fname in files:
                if fnmatch.fnmatch(fname.lower(), pat) or (pat != "*" and pat.strip("*") in fname.lower()):
                    fpath = Path(root) / fname
                    try:
                        st = fpath.stat()
                        matches.append({
                            "name": fname,
                            "path": str(fpath),
                            "size_bytes": int(st.st_size),
                        })
                    except OSError:
                        matches.append({"name": fname, "path": str(fpath)})
                    if len(matches) >= cap:
                        return {
                            "status": "success",
                            "dir": str(target_dir),
                            "pattern": name_pattern,
                            "count": len(matches),
                            "truncated": True,
                            "files": matches,
                        }

        return {
            "status": "success",
            "dir": str(target_dir),
            "pattern": name_pattern,
            "count": len(matches),
            "truncated": False,
            "files": matches,
        }
    except Exception as e:
        return {"status": "error", "error": f"Failed to find files in '{dir_path}': {str(e)}"}


def search_files(project_name: str, query: str, dir_path: str = ".", file_pattern: Optional[str] = None) -> Dict[str, Any]:
    """Searches for a text or regex pattern across files in a workspace or safe OS folder."""
    try:
        if not query or not str(query).strip():
            return {"status": "error", "error": "Search query cannot be empty."}

        raw_dir = str(dir_path or ".").strip()
        target_dir = resolve_safe_project_path(project_name, raw_dir if raw_dir != "." else "")
        if not target_dir.exists():
            return {"status": "error", "error": f"Path '{dir_path}' does not exist."}

        skip_dirs = {".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build"}
        try:
            pattern = re.compile(str(query), re.IGNORECASE)
        except re.error:
            pattern = re.compile(re.escape(str(query)), re.IGNORECASE)

        matches = []
        files_scanned = 0
        search_roots = [target_dir] if target_dir.is_file() else target_dir.rglob(file_pattern or "*")

        for p in search_roots:
            if not p.is_file():
                continue
            if any(part in skip_dirs for part in p.parts):
                continue
            if p.suffix.lower() in (".pyc", ".exe", ".dll", ".png", ".jpg", ".jpeg", ".ico", ".zip", ".gguf", ".bin", ".onnx"):
                continue
            files_scanned += 1
            if files_scanned > 600:
                break
            try:
                if p.stat().st_size > 512 * 1024:
                    continue
                content = p.read_text(encoding="utf-8", errors="ignore")
                for line_idx, line in enumerate(content.splitlines(), start=1):
                    if pattern.search(line):
                        matches.append({
                            "file": str(p),
                            "line": line_idx,
                            "text": line.strip()[:160]
                        })
                        if len(matches) >= 40:
                            break
            except Exception:
                continue
            if len(matches) >= 40:
                break

        return {
            "status": "success",
            "query": query,
            "directory": str(target_dir),
            "files_scanned": files_scanned,
            "match_count": len(matches),
            "matches": matches
        }
    except Exception as e:
        return {"status": "error", "error": f"Search failed: {str(e)}"}


def update_plan(project_name: str, steps: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Updates the agent's live step-by-step execution checklist shown to the user."""
    try:
        from backend.core.agent_progress import set_project_plan
        if not isinstance(steps, list) or not steps:
            return {"status": "error", "error": "Provide a non-empty list of step objects: [{'title': '...', 'status': 'in_progress|pending|done'}]"}
        normalized = set_project_plan(project_name, steps)
        return {
            "status": "success",
            "step_count": len(normalized),
            "steps": normalized,
            "message": f"Plan updated ({sum(1 for s in normalized if s['status'] == 'done')}/{len(normalized)} done)."
        }
    except Exception as e:
        return {"status": "error", "error": f"Failed to update plan: {str(e)}"}


def list_project_files(project_name: str) -> Dict[str, Any]:
    """Lists all files in the project directory."""
    try:
        clean_proj = sanitize_project_name(project_name)
        proj_dir = get_project_dir(clean_proj)
        if not proj_dir.exists():
            return {"status": "success", "project": clean_proj, "files": []}

        files = []
        for p in proj_dir.rglob("*"):
            if p.is_file():
                rel = p.relative_to(proj_dir).as_posix()
                files.append({
                    "path": rel,
                    "size_bytes": p.stat().st_size,
                    "modified": time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(p.stat().st_mtime))
                })

        return {"status": "success", "project": clean_proj, "total_files": len(files), "files": files}
    except Exception as e:
        return {"status": "error", "error": f"Failed to list files: {str(e)}"}


def run_in_sandbox(code: str, language: str = "python", stdin_input: Optional[str] = None) -> Dict[str, Any]:
    """
    Executes code in the isolated Docker / kernel job sandbox with:
    - Pre-execution AST check for host destruction
    - --network none air-gap
    - 256MB RAM limit and 4s process timeout
    """
    try:
        from backend.core.sandbox import execute_in_sandbox
        result = execute_in_sandbox(
            code=code,
            language=language or "python",
            timeout_seconds=4.0,
            stdin_input=stdin_input
        )
        return result
    except Exception as e:
        return {"status": "error", "error": f"Sandbox execution error: {str(e)}"}


def search_knowledge_vault(query: str, model_scope: Optional[str] = None) -> Dict[str, Any]:
    """Searches the model-scoped cybersecurity and engineering RAG vector database."""
    try:
        from backend.core.cyber_rag import search_knowledge
        results = search_knowledge(query, top_k=3, model_scope=model_scope)
        formatted = []
        for r in results:
            formatted.append({
                "title": r.get("title"),
                "external_id": r.get("external_id"),
                "summary": r.get("content", "")[:280] + ("..." if len(r.get("content", "")) > 280 else ""),
                "mitigation": r.get("mitigation"),
                "score": r.get("score")
            })
        return {"status": "success", "query": query, "results": formatted}
    except Exception as e:
        return {"status": "error", "error": f"Knowledge vault query error: {str(e)}"}


def search_internet_dataset(query: str) -> Dict[str, Any]:
    """
    Searches the internet and Hugging Face Datasets Hub for real-world datasets,
    technical documentation, schemas, and specifications matching the query.
    """
    import urllib.request
    import urllib.parse
    clean_q = (query or "").strip()
    if not clean_q:
        return {"status": "error", "error": "Query cannot be empty"}

    results = []

    # 1. Search Hugging Face Datasets API
    search_terms = [clean_q]
    words = clean_q.split()
    if len(words) > 2:
        search_terms.append(" ".join(words[:2]))
        if len(words) > 3:
            search_terms.append(words[0])

    for st in search_terms:
        if results:
            break
        try:
            url = f"https://huggingface.co/api/datasets?search={urllib.parse.quote(st)}&limit=5&full=true"
            req = urllib.request.Request(url, headers={"User-Agent": "AITrainer-Agent/1.0"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                for item in data[:4]:
                    ds_id = item.get("id")
                    desc = item.get("description", "") or ""
                    desc_clean = re.sub(r'[\r\n\t]+', ' ', desc).strip()
                    if len(desc_clean) > 240:
                        desc_clean = desc_clean[:240] + "..."
                    tags = [t for t in item.get("tags", []) if isinstance(t, str) and not t.startswith("region:")][:4]
                    results.append({
                        "source": "Hugging Face Datasets",
                        "dataset_id": ds_id,
                        "description": desc_clean or f"Authoritative dataset for {st}",
                        "tags": tags,
                        "downloads": item.get("downloads", 0)
                    })
        except Exception as e:
            print(f"[DATASET SEARCH WARNING]: HF search error for '{st}': {e}")

    # 2. Local Gateway Grounded Datasets Fallback
    try:
        from backend.core.knowledge_gateway import reload_gateway_datasets
        gw_datasets = reload_gateway_datasets()
        lowered = clean_q.lower()
        for ds in gw_datasets:
            kws = [k.lower() for k in ds.get("keywords", [])]
            if any(k in lowered or lowered in k for k in kws):
                results.append({
                    "source": "Local Grounded Dataset",
                    "dataset_id": ds.get("id"),
                    "name": ds.get("name"),
                    "description": ds.get("description", ""),
                    "archetype": ds.get("architecture", {}).get("archetype", "")
                })
    except Exception:
        pass

    return {
        "status": "success",
        "query": clean_q,
        "datasets_found": len(results),
        "results": results
    }


def search_web_docs(query: str, project_name: Optional[str] = None) -> Dict[str, Any]:
    """
    Privacy-preserving live web search for documentation, libraries, and CDN scripts.
    Features:
      1. Zero-tracking DuckDuckGo transport (no IP logs, no cookies, no accounts).
      2. In-flight secret & file-path scrubbing (no tokens or local paths ever leave machine).
      3. Automatic privacy-mode gating: if a project is marked private (.private), external web search is blocked.
    """
    import urllib.request
    import urllib.parse
    import html as html_lib
    import re

    clean_q = (query or "").strip()
    if not clean_q:
        return {"status": "error", "error": "Query cannot be empty"}

    # 0. Global Air-Gapped Privacy Mode Gate
    try:
        from backend.core.privacy_mode import is_air_gapped
        if is_air_gapped():
            return {
                "status": "privacy_blocked",
                "query": clean_q,
                "offline": True,
                "message": "External web search blocked in Air-Gapped Local Privacy Mode. Using local files & offline RAG only."
            }
    except Exception:
        pass

    # 1. Project-level Privacy Check
    if project_name:
        try:
            from backend.core.memory_manager import get_memory_store, PROJECTS_ROOT
            store = get_memory_store()
            clean_p = sanitize_project_name(project_name)
            p_dir = PROJECTS_ROOT / clean_p
            if clean_p in store.get("excluded_projects", []) or (p_dir / ".private").exists() or (p_dir / ".nomemory").exists():
                return {
                    "status": "privacy_blocked",
                    "query": clean_q,
                    "offline": True,
                    "message": f"Web search is disabled for confidential project '{clean_p}' to guarantee 100% air-gap privacy. Using local knowledge vault."
                }
        except Exception:
            pass

    # 2. In-flight Secret & File Path Scrubber (Marcus Kane AppSec)
    sanitized_q = clean_q
    # Strip local OS paths
    sanitized_q = re.sub(r'[A-Za-z]:\\[^\s"\']+', '[PATH_REDACTED]', sanitized_q)
    sanitized_q = re.sub(r'/(?:home|Users|root|var|etc)/[^\s"\']+', '[PATH_REDACTED]', sanitized_q)
    # Strip API tokens & keys
    sanitized_q = re.sub(r'\b(?:sk|ghp|gho|rpa|AKIA)[a-zA-Z0-9_\-]{16,}\b', '[SECRET_REDACTED]', sanitized_q)
    sanitized_q = re.sub(r'(?:api_key|password|secret)[=:\s]+[^\s,;&]+', '[CREDENTIAL_REDACTED]', sanitized_q, flags=re.IGNORECASE)

    # 3. Dual-Engine Web Search: SerpAPI Google Search (Priority 1) -> DuckDuckGo HTML (Fallback)
    import json
    import os
    results = []
    engine_used = "duckduckgo"

    serp_key = None
    try:
        from backend.core.config import settings
        serp_key = getattr(settings, "SERP_API_KEY", None)
    except Exception:
        pass
    if not serp_key or serp_key == "FILL_ME_IN":
        serp_key = os.getenv("SERP_API_KEY")

    if serp_key and serp_key != "FILL_ME_IN":
        try:
            params = urllib.parse.urlencode({
                "q": sanitized_q,
                "api_key": serp_key,
                "engine": "google",
                "num": 5
            })
            serp_url = f"https://serpapi.com/search.json?{params}"
            req = urllib.request.Request(
                serp_url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; UnleashAgent/1.0)"}
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                serp_data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                organic = serp_data.get("organic_results", [])
                for item in organic[:5]:
                    title = item.get("title") or "Search Result"
                    link_url = item.get("link") or ""
                    clean_snippet = item.get("snippet") or ""
                    if not clean_snippet and item.get("snippet_highlighted_words"):
                        clean_snippet = " ".join(item.get("snippet_highlighted_words"))
                    if not clean_snippet:
                        clean_snippet = title

                    try:
                        from backend.core.prompt_injection_guard import wrap_untrusted_content
                        guarded_snippet = wrap_untrusted_content(clean_snippet, source=link_url)
                    except Exception:
                        guarded_snippet = clean_snippet

                    results.append({
                        "title": title,
                        "snippet": guarded_snippet,
                        "url": link_url
                    })
            if results:
                engine_used = "google_serpapi"
        except Exception:
            # SerpAPI quota reached or network error -> proceed to DuckDuckGo fallback
            results = []

    # Fallback to DuckDuckGo HTML Query if SerpAPI is not configured or returned no results
    if not results:
        try:
            url = "https://html.duckduckgo.com/html/"
            data = urllib.parse.urlencode({"q": sanitized_q}).encode("utf-8")
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5"
            }
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw_html = resp.read().decode("utf-8", errors="ignore")

            # Parse snippets and URLs
            snippets = re.findall(r'<a class="result__snippet[^>]*>(.*?)</a>', raw_html, re.DOTALL)
            links = re.findall(r'<a class="result__url"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', raw_html, re.DOTALL)

            for i in range(min(4, len(snippets))):
                clean_snippet = re.sub(r'<[^>]+>', '', snippets[i]).strip()
                clean_snippet = html_lib.unescape(clean_snippet)
                link_url = links[i][0].strip() if i < len(links) else ""
                if link_url.startswith("//"):
                    link_url = "https:" + link_url

                try:
                    from backend.core.prompt_injection_guard import wrap_untrusted_content
                    guarded_snippet = wrap_untrusted_content(clean_snippet, source=link_url)
                except Exception:
                    guarded_snippet = clean_snippet

                results.append({
                    "title": f"Documentation Result {i+1}",
                    "snippet": guarded_snippet,
                    "url": link_url
                })
        except Exception:
            pass

    if results:
        return {
            "status": "success",
            "query": sanitized_q,
            "engine": engine_used,
            "privacy_protected": True,
            "results_count": len(results),
            "results": results
        }

    # 4. Fallback to local RAG if external web is unreachable
    try:
        from backend.core.cyber_rag import search_knowledge
        local_res = search_knowledge(sanitized_q, top_k=2)
        if local_res:
            return {
                "status": "fallback_local",
                "query": sanitized_q,
                "offline": True,
                "results": [
                    {"title": r.get("title", "Local Knowledge"), "snippet": r.get("content", "")[:250], "url": "local://vault"}
                    for r in local_res
                ]
            }
    except Exception:
        pass

    return {
        "status": "offline",
        "query": sanitized_q,
        "message": "Web search offline or timed out. Proceeding with local model knowledge."
    }


def run_terminal_command(project_name: str, command: str) -> Dict[str, Any]:
    """Executes a terminal or test command inside the isolated Docker container or project sandbox."""
    try:
        from backend.core.container_runner import execute_in_isolated_container
        return execute_in_isolated_container(project_name, command)
    except Exception as e:
        return {"status": "error", "error": f"Terminal runner error: {str(e)}"}


# ============================================================================
# TOOL REGISTRY & DISPATCHER
# ============================================================================

def edit_project_file(
    project_name: str,
    file_path: str,
    target: str,
    replacement: str,
    replace_all: bool = False
) -> Dict[str, Any]:
    """
    Surgically replaces a specific code snippet or block within an existing file.
    Tier-1 Multi-Pass Matcher:
      Pass 1: Exact byte match
      Pass 2: Newline-normalized match (\r\n vs \n)
      Pass 3: Whitespace-trimmed line-block anchor match (handles indentation drift)
    Guarantees:
      - Validates syntax post-edit (JS, Python, JSON)
      - Returns line-diff stats (-X / +Y lines)
      - Zero placeholder hazard
    """
    try:
        target_path = resolve_safe_project_path(project_name, file_path)
        if not target_path.exists() or not target_path.is_file():
            return {"status": "error", "error": f"File '{file_path}' does not exist in project '{project_name}'. Cannot edit."}

        original_content = target_path.read_text(encoding="utf-8", errors="replace")
        new_content = None
        occurrences = 0

        # Pass 1: Exact substring match
        if target in original_content:
            occurrences = original_content.count(target)
            count_to_rep = occurrences if replace_all else 1
            new_content = original_content.replace(target, replacement, count_to_rep)

        # Pass 2: Line-ending normalized match
        if new_content is None:
            normalized_orig = original_content.replace("\r\n", "\n")
            normalized_target = target.replace("\r\n", "\n")
            normalized_rep = replacement.replace("\r\n", "\n")
            if normalized_target in normalized_orig:
                occurrences = normalized_orig.count(normalized_target)
                count_to_rep = occurrences if replace_all else 1
                new_content = normalized_orig.replace(normalized_target, normalized_rep, count_to_rep)

        # Pass 3: Fuzzy / whitespace-trimmed contiguous line-block match
        if new_content is None:
            orig_lines = original_content.replace("\r\n", "\n").splitlines(keepends=True)
            target_lines = [l.strip() for l in target.replace("\r\n", "\n").splitlines() if l.strip()]
            
            if target_lines and len(target_lines) <= len(orig_lines):
                # Scan for contiguous block where stripped lines match
                matched_start = -1
                matched_end = -1
                t_len = len(target_lines)

                for i in range(len(orig_lines) - t_len + 1):
                    window = [orig_lines[i + j].strip() for j in range(t_len)]
                    if window == target_lines:
                        matched_start = i
                        matched_end = i + t_len
                        occurrences = 1
                        break

                if matched_start != -1:
                    rep_block = replacement if replacement.endswith("\n") else replacement + "\n"
                    new_content = "".join(orig_lines[:matched_start]) + rep_block + "".join(orig_lines[matched_end:])

        # Pass 4: Strip accidental read_file line-number prefixes (e.g. "4:   \"debug\": True,")
        if new_content is None and re.search(r"^\s*\d+:\s?", target, flags=re.MULTILINE):
            stripped_target = re.sub(r"(?m)^\s*\d+:\s?", "", target).strip("\n")
            stripped_rep = re.sub(r"(?m)^\s*\d+:\s?", "", replacement).strip("\n")
            if stripped_target:
                normalized_orig = original_content.replace("\r\n", "\n")
                normalized_st = stripped_target.replace("\r\n", "\n")
                normalized_sr = stripped_rep.replace("\r\n", "\n")
                if normalized_st in normalized_orig:
                    occurrences = normalized_orig.count(normalized_st)
                    count_to_rep = occurrences if replace_all else 1
                    new_content = normalized_orig.replace(normalized_st, normalized_sr, count_to_rep)

        if new_content is None:
            return {
                "status": "error",
                "error": f"Target string not found in '{file_path}'. Ensure 'target' matches existing characters and lines.",
                "hint": "Inspect the file first with 'read_project_file' to copy the exact lines to replace."
            }

        json_repair_warning: Optional[str] = None
        # Multi-language Syntax Validation Gates
        ext = target_path.suffix.lower()
        if ext == ".js":
            from backend.core.workspace_validator import validate_javascript_syntax
            js_val = validate_javascript_syntax(new_content, file_path)
            if not js_val.get("valid"):
                return {
                    "status": "error",
                    "error": f"JavaScript syntax validation failed after edit in '{file_path}': {js_val.get('error')}"
                }
        elif ext == ".py":
            from backend.core.workspace_validator import validate_python_syntax
            py_val = validate_python_syntax(new_content, file_path)
            if not py_val.get("valid"):
                return {
                    "status": "error",
                    "error": f"Python syntax validation failed after edit in '{file_path}': {py_val.get('error')}"
                }
        elif ext == ".json":
            try:
                import json
                json.loads(new_content)
            except Exception as je:
                was_valid_json = False
                try:
                    import json as _json_check
                    _json_check.loads(original_content)
                    was_valid_json = True
                except Exception:
                    was_valid_json = False
                if was_valid_json:
                    return {
                        "status": "error",
                        "error": f"JSON syntax validation failed after edit in '{file_path}': {je}"
                    }
                json_repair_warning = f"JSON still has remaining syntax error ({je}); fix the remaining line(s) next."

        # Secret Scrubber: Redact any accidental secrets in replacement
        try:
            from backend.core.secret_scrubber import SecretScrubber
            scrubbed_new, sec_dets = SecretScrubber.scrub_text(new_content)
            if sec_dets:
                new_content = scrubbed_new
        except Exception:
            pass

        # Commit edit to disk
        target_path.write_text(new_content, encoding="utf-8")
        
        orig_line_cnt = len(target.splitlines())
        rep_line_cnt = len(replacement.splitlines())
        res_payload: Dict[str, Any] = {
            "status": "success",
            "file": file_path,
            "bytes_written": len(new_content),
            "lines_removed": orig_line_cnt,
            "lines_added": rep_line_cnt,
            "occurrences_replaced": occurrences,
            "message": f"Successfully applied surgical edit to '{file_path}' (-{orig_line_cnt}/+{rep_line_cnt} lines)"
        }
        if json_repair_warning:
            res_payload["warning"] = json_repair_warning
        try:
            from backend.core.repo_intelligence import run_diagnostics
            diag = run_diagnostics(get_project_dir(sanitize_project_name(project_name)), file_path, content=new_content)
            if diag.get("diagnostics"):
                res_payload["diagnostics"] = diag["diagnostics"]
                diag_msg = f"[DIAGNOSTICS]: {diag['summary']}"
                res_payload["warning"] = f"{res_payload['warning']}\n{diag_msg}".strip() if res_payload.get("warning") else diag_msg
        except Exception:
            pass
        return res_payload
    except Exception as e:
        return {"status": "error", "error": f"Failed to edit file '{file_path}': {str(e)}"}


def delete_project_file(project_name: str, file_path: str) -> Dict[str, Any]:
    """
    Safely deletes a file from the project workspace.
    Automatically captures a time-machine snapshot before deletion so rollback is always possible.
    """
    try:
        clean_proj = sanitize_project_name(project_name)
        target = resolve_safe_project_path(clean_proj, file_path)
        if not target.exists() or not target.is_file():
            return {"status": "error", "error": f"File '{file_path}' does not exist in workspace."}

        # Take pre-action micro-snapshot before deletion for 1-click rollback
        snap_id = None
        try:
            from backend.core.workspace_snapshot import create_snapshot
            snap_res = create_snapshot(clean_proj, step_label="pre_delete", description=f"Safety snapshot before deleting {file_path}")
            snap_id = snap_res.get("snapshot_id")
        except Exception:
            pass

        target.unlink()
        return {
            "status": "success",
            "file": file_path,
            "project": clean_proj,
            "snapshot_id": snap_id,
            "message": f"Successfully deleted '{file_path}' from workspace. (Safety rollback snapshot created: {snap_id})"
        }
    except Exception as e:
        return {"status": "error", "error": f"Failed to delete file '{file_path}': {str(e)}"}


def get_project_tree(project_name: str) -> Dict[str, Any]:
    """Generates a hierarchical workspace tree with file sizes and structure."""
    try:
        clean_proj = sanitize_project_name(project_name)
        proj_dir = get_project_dir(clean_proj)
        from backend.core.symbol_extractor import get_workspace_tree
        tree_text = get_workspace_tree(proj_dir)
        return {
            "status": "success",
            "project": clean_proj,
            "tree": tree_text
        }
    except Exception as e:
        return {"status": "error", "error": f"Failed to get workspace tree: {str(e)}"}


AGENT_TOOLS_SCHEMA = [
    {
        "name": "delete_project_file",
        "description": "Delete a file from the project workspace. Triggers a Human-in-the-Loop confirmation gate and saves an automatic time-machine rollback snapshot before unlinking.",
        "parameters": {
            "file_path": "Relative path to file in project workspace to delete"
        }
    },
    {
        "name": "edit_project_file",
        "description": "Surgically edit an existing file by replacing an exact code snippet or function block without wiping or rewriting the entire file. Use 'read_project_file' first to find the exact target string.",
        "parameters": {
            "file_path": "Relative path to file at any arbitrary nested location (e.g. 'main.py', 'src/api/auth.py', 'database/schema.sql', 'docker-compose.yml', 'index.html')",
            "target": "Exact existing code string to be replaced (must match whitespace exactly)",
            "replacement": "New code string to replace the target with"
        }
    },
    {
        "name": "get_project_tree",
        "description": "Get a visual hierarchical tree of all files and folders in the workspace with sizes.",
        "parameters": {}
    },
    {
        "name": "write_project_file",
        "description": "Create or overwrite a file at any arbitrary nested path in the project workspace (e.g. main.py, src/api/auth.py, database/schema.sql, docker-compose.yml, index.html).",
        "parameters": {
            "file_path": "Relative path to file at any arbitrary nested location (e.g. 'main.py', 'src/api/auth.py', 'database/schema.sql', 'docker-compose.yml', 'index.html')",
            "content": "Full content of the file to write"
        }
    },
    {
        "name": "append_project_file",
        "description": "Append code or text to an existing file in the project workspace, enabling chunked multi-thousand line generation without truncation.",
        "parameters": {
            "file_path": "Relative path to file at any arbitrary nested location (e.g. 'main.py', 'models.py', 'index.html')",
            "content": "Code or text content to append"
        }
    },
    {
        "name": "read_project_file",
        "description": "Read the contents of a file in the project workspace (or specify 'project_name' to inspect and reuse code from any past project in persistent memory).",
        "parameters": {
            "file_path": "Relative path to file at any arbitrary nested location (e.g. 'main.py', 'src/app.js')",
            "project_name": "Optional name of a past project from persistent memory to inspect"
        }
    },
    {
        "name": "remember_preference",
        "description": "Store a user preference, architectural guideline, or custom fact in persistent cross-session memory so the agent remembers it across all future projects and sessions.",
        "parameters": {
            "category": "Category: 'profile', 'guideline', 'rule', or 'fact'",
            "key": "Setting or fact identifier (e.g. 'preferred_theme', 'css_framework')",
            "value": "The preference, guideline, or fact text to persist"
        }
    },
    {
        "name": "list_project_files",
        "description": "List all files currently created in this project.",
        "parameters": {}
    },
    {
        "name": "run_terminal_command",
        "description": "Execute a terminal, script, or test command inside the isolated project workspace (e.g. 'python test.py', 'pytest', 'node -c app.js'). Runs inside an air-gapped Docker container (--network none) or secure sandbox.",
        "parameters": {
            "command": "The terminal command to execute inside the project workspace"
        }
    },
    {
        "name": "run_in_sandbox",
        "description": "Execute code safely in the air-gapped Docker / kernel sandbox to test, lint, or run scripts. Output and errors are returned.",
        "parameters": {
            "code": "The code string to execute",
            "language": "python, javascript, powershell, or batch"
        }
    },
    {
        "name": "search_knowledge_vault",
        "description": "Query the verified RAG knowledge vault for CVEs, MITRE ATT&CK techniques, and technical documentation.",
        "parameters": {
            "query": "Search query or keyword"
        }
    },
    {
        "name": "search_internet_dataset",
        "description": "Search the internet and Hugging Face Hub for real-world datasets, technical specifications, and API schemas relevant to the user prompt.",
        "parameters": {
            "query": "Keywords or topic to search (e.g. 'snake game', 'crypto price tracker', 'flower taxonomy')"
        }
    },
    {
        "name": "search_web_docs",
        "description": "Privacy-preserving web documentation search. Look up real-world library docs, API references, CDN script tags, CSS frameworks, or code snippets (e.g. 'Leaflet map quickstart CDN', 'Chart.js v4 line chart example'). Queries are scrubbed for privacy and zero tracking.",
        "parameters": {
            "query": "Keywords or library documentation topic to search"
        }
    },
    {
        "name": "verify_workspace_integrity",
        "description": "Automated code compiler and contract verification. Checks JavaScript syntax compilation, HTML links, and event listeners to ensure all buttons and features work properly without crashing.",
        "parameters": {}
    },
    {
        "name": "launch_application",
        "description": "Launch desktop applications, Windows system utilities, or protocol handlers (e.g. 'whatsapp', 'terminal', 'vscode', 'spotify', 'chrome', 'calc', 'notepad', 'settings', 'taskmgr', 'explorer', 'discord', 'slack'). Automatically falls back to browser web app if desktop app is not installed.",
        "parameters": {
            "app_name": "Name or alias of application to launch (e.g. 'whatsapp', 'terminal', 'vscode', 'spotify', 'calc', 'notepad')",
            "args": "Optional arguments or file path to pass to the application"
        }
    },
    {
        "name": "get_workstation_telemetry",
        "description": "Inspect live Windows workstation hardware telemetry directly from physical kernel registers and GPU sensors (RAM usage, battery/power state, GPU thermals and load for RTX 3050, active foreground window, and top memory processes). Returns pure JSON hardware metrics in <1ms without any hallucinations.",
        "parameters": {}
    },
    {
        "name": "open_browser_url",
        "description": "Open a website, web application, search query, or link in the user's default Windows web browser (e.g. 'https://youtube.com', 'https://web.whatsapp.com', 'https://github.com').",
        "parameters": {
            "url": "Web URL to open in default browser"
        }
    },
    {
        "name": "system_control",
        "description": "Inspect real-time hardware telemetry, running processes, Windows system logs, or control system settings. Supported actions: 'processes' or 'top_processes' (inspect top CPU & RAM processes), 'logs' or 'check_logs' (inspect recent system event logs/errors), 'diagnostics' or 'heating' (inspect GPU thermals, CPU, RAM metrics), 'get_system_info' (RAM, CPU cores, battery level, free disk space), 'get_clipboard' (read clipboard), 'set_clipboard' (copy text), 'volume_mute', 'volume_up', 'volume_down', 'lock_workstation'.",
        "parameters": {
            "action": "Action to execute: 'processes', 'logs', 'diagnostics', 'heating', 'get_system_info', 'get_clipboard', 'set_clipboard', 'volume_mute', 'volume_up', 'volume_down', 'lock_workstation'",
            "value": "Optional value for actions like 'set_clipboard' (the text) or 'volume_up'/'volume_down' (number of steps)"
        }
    },
    {
        "name": "get_current_time",
        "description": "Get the precise real-time system clock, local time, date, day of the week, and timezone from the Windows host machine.",
        "parameters": {}
    },
    {
        "name": "send_desktop_notification",
        "description": "Display a native Windows desktop toast alert / notification popup on the user's screen.",
        "parameters": {
            "title": "Title of notification",
            "message": "Body text of notification"
        }
    },
    {
        "name": "run_host_cli",
        "description": "Execute a command directly on the host Windows machine outside the container sandbox. Used when the user explicitly requests host OS CLI execution (e.g. checking host git status, host system info, running local utilities).",
        "parameters": {
            "command": "The command line string to execute on the host Windows machine",
            "timeout": "Optional timeout in seconds (default 15)"
        }
    },
    {
        "name": "browser_navigate",
        "description": "Navigate to any web page or web application in Chrome/Edge. Returns page title, current URL, HTTP status, and text preview.",
        "parameters": {
            "url": "Target website or web app URL to visit (e.g. 'https://github.com/trending', 'https://news.ycombinator.com')",
            "headless": "Optional boolean: True (default) for fast background browsing, False to show a visible browser window"
        }
    },
    {
        "name": "browser_click",
        "description": "Click a link, button, or interactive element on the active web page by CSS selector or visible text.",
        "parameters": {
            "selector": "CSS selector of element to click (e.g. 'button.submit', 'a.read-more')",
            "text": "Optional visible text content of element to click (e.g. 'Next', 'Sign in', 'Search')"
        }
    },
    {
        "name": "browser_type",
        "description": "Type text into a search bar, input box, or form field on the active web page.",
        "parameters": {
            "selector": "CSS selector of input element (e.g. 'input[name=q]', '#search-input')",
            "text": "Text string to enter into the input",
            "press_enter": "Optional boolean: whether to submit Enter key after typing (default False)"
        }
    },
    {
        "name": "browser_extract",
        "description": "Extract clean readable text and top link URLs from the active web page.",
        "parameters": {
            "selector": "Optional CSS selector to extract from specific section (e.g. 'article', '.content', 'main')",
            "max_chars": "Optional maximum character length to extract (default 4000)"
        }
    },
    {
        "name": "browser_screenshot",
        "description": "Capture a full visual PNG screenshot of the active web page for verification or VLM inspection.",
        "parameters": {
            "filename": "Optional name for screenshot image file (default 'screenshot_<timestamp>.png')",
            "full_page": "Optional boolean: whether to capture the full scrollable page (default False)"
        }
    },
    {
        "name": "browser_search_and_read",
        "description": "Autonomous web intelligence search: queries the live web, visits the top authoritative source, and extracts clean article text and summaries.",
        "parameters": {
            "query": "Search query or question (e.g. 'latest release features of python 3.12', 'fastapi background tasks tutorial')",
            "num_results": "Optional number of top search results to inspect (default 3)"
        }
    },
    {
        "name": "browser_scroll",
        "description": "Scroll the active web page down, up, or to the bottom/top to reveal lazy-loaded content or comments.",
        "parameters": {
            "direction": "Direction: 'down' (default), 'up', 'bottom', or 'top'",
            "amount": "Optional pixel scroll amount (default 800)"
        }
    },
    {
        "name": "browser_close",
        "description": "Close the active browser session and release memory.",
        "parameters": {}
    },
    {
        "name": "capture_desktop_screen",
        "description": "Capture a high-resolution PNG screenshot of the user's Windows desktop or active screen.",
        "parameters": {
            "filename": "Optional output filename (e.g. 'error_state.png')",
            "region": "Optional [x, y, width, height] crop box"
        }
    },
    {
        "name": "list_open_windows",
        "description": "Perceive and list all currently active GUI application windows on the desktop (e.g. WhatsApp, Chrome, VS Code, Terminal).",
        "parameters": {}
    },
    {
        "name": "focus_window",
        "description": "Bring an open application window to the foreground by matching its title, process name, or PID.",
        "parameters": {
            "title": "Window title or process name to activate (e.g. 'WhatsApp', 'Brave', 'Terminal')"
        }
    },
    {
        "name": "analyze_screen_vision",
        "description": "Visually analyze the screen or a screenshot using multi-modal AI (Gemini Vision / Moondream). Extracts errors, traces, UI state, and answers questions about what is on screen.",
        "parameters": {
            "prompt": "Specific visual question or instruction (e.g. 'What error is shown in the terminal?', 'Describe the active window')",
            "image_path": "Optional path to existing screenshot; captures desktop automatically if omitted"
        }
    },
    {
        "name": "desktop_click",
        "description": "Click anywhere on the desktop or inside active application windows (left, right, middle, single, double-click).",
        "parameters": {
            "x": "Optional horizontal pixel coordinate (omitted clicks current position)",
            "y": "Optional vertical pixel coordinate (omitted clicks current position)",
            "button": "Mouse button: 'left' (default), 'right', or 'middle'",
            "clicks": "Number of clicks: 1 (single, default) or 2 (double-click)"
        }
    },
    {
        "name": "desktop_type",
        "description": "Type text into the active desktop application window (e.g. WhatsApp, Slack, VS Code, Terminal) with Unicode support.",
        "parameters": {
            "text": "Text to type into the focused input field",
            "press_enter": "Whether to press Enter key after typing (default False, set True to send messages)"
        }
    },
    {
        "name": "desktop_hotkey",
        "description": "Execute native Windows keyboard shortcut or special key (e.g. 'ctrl+c', 'ctrl+v', 'ctrl+s', 'alt+tab', 'win+d', 'enter', 'esc').",
        "parameters": {
            "keys": "Shortcut combination (e.g. 'ctrl+c', 'alt+tab', 'win+d', 'ctrl+shift+p')"
        }
    },
    {
        "name": "gui_computer_use",
        "description": "Self-healing desktop GUI control: resolves UI targets via Windows UI Automation first then vision fallback, verifies state change/popups after acting, and caches verified selectors in procedural memory.",
        "parameters": {
            "action": "click_target | double_click_target | type_target | right_click | move | click | double_click | type | press | scroll",
            "target": "Element description to locate via UIA/Vision (e.g. 'Save button', 'Search box')",
            "text": "Text to type (or fallback target description for click_target)",
            "x": "Optional screen X coordinate",
            "y": "Optional screen Y coordinate",
            "key": "Optional key/hotkey to press (e.g. 'enter', 'ctrl+s')",
            "window_title": "Optional window title filter for UIA tree lookup",
            "press_enter": "Optional boolean to press Enter after typing",
            "amount": "Optional scroll amount (positive=up, negative=down)"
        }
    },
    {
        "name": "inspect_desktop_ui",
        "description": "Inspect real interactive UI controls (buttons, inputs, menu items, tabs, and screen bounds) of the active or target Windows desktop app via Windows UI Automation before clicking.",
        "parameters": {
            "window_title": "Optional window title filter (omitted inspects the currently focused window)",
            "limit": "Max controls to return (default 35, max 80)"
        }
    },
    {
        "name": "generate_image",
        "description": "Generate or edit an image using the user's configured image engine (local ComfyUI/A1111 or cloud Gemini/OpenAI). Pass reference_images only when editing or remixing an existing image.",
        "parameters": {
            "prompt": "Detailed visual description of the image to generate or edit",
            "aspect_ratio": "Optional: '1:1', '16:9', '9:16', '4:3', or '3:4' (default '1:1')",
            "reference_images": "Optional list of existing image paths/filenames to edit or remix (leave empty for fresh images)",
            "provider": "Optional override: 'auto', 'gemini', 'openai', 'comfyui', or 'a1111'"
        }
    },
    {
        "name": "list_connected_accounts",
        "description": "List all user-connected external accounts (REST APIs, IMAP/SMTP email, MCP servers, browser sessions) and their masked status without ever exposing tokens or passwords.",
        "parameters": {}
    },
    {
        "name": "watch_account",
        "description": "Manage battery-friendly on-demand watchers for any connected account. Idle by default (zero background polling) until explicitly created. Supports list, add, check_now, pause, resume, delete.",
        "parameters": {
            "action": "'list', 'add', 'check_now', 'pause', 'resume', or 'delete'",
            "account_id": "Target connected account ID (required for action='add')",
            "label": "Short human-readable watcher label (required for action='add')",
            "watch_id": "Watcher ID (for 'check_now', 'pause', 'resume', 'delete')",
            "endpoint_or_folder": "Optional REST path (e.g. '/notifications') or IMAP folder (default 'INBOX')",
            "contains": "Optional case-insensitive text filter to match",
            "sender_filter": "Optional sender/origin substring filter",
            "interval_sec": "Optional polling interval in seconds (min 60, default 900)",
            "one_shot": "Optional boolean: auto-stop watcher after first match (default true)"
        }
    },
    {
        "name": "queue_account_action",
        "description": "Queue a mutating REST API request (POST/PUT/PATCH/DELETE) for a connected api_token account under human approval. NEVER executes immediately — waits for user 1-click Approve in Settings.",
        "parameters": {
            "account_id": "Target connected api_token account ID",
            "summary": "Clear plain-language summary of what this action will do",
            "method": "'POST', 'PUT', 'PATCH', or 'DELETE' (default 'POST')",
            "path": "Relative API path (e.g. '/repos/owner/repo/issues/1/comments')",
            "payload": "Optional JSON request body object"
        }
    },
    {
        "name": "media_edit",
        "description": "Edit, trim, speed-adjust, crop to 9:16 vertical Reels, mute, convert, or probe video/audio files deterministically using bundled ffmpeg.",
        "parameters": {
            "operation": "probe | trim | crop_vertical | speed | extract_audio | mute | convert",
            "input_path": "Path to input video or audio file inside the workspace/user paths",
            "output_path": "Optional output file path (auto-generated alongside input if omitted)",
            "start_sec": "Optional start time in seconds for trim (default 0)",
            "end_sec": "Optional end time in seconds for trim",
            "duration_sec": "Optional clip duration in seconds for trim",
            "speed_factor": "Optional playback speed multiplier for speed (e.g. 1.5, 2.0, 0.75)",
            "audio_format": "Optional audio extension for extract_audio (default 'mp3')"
        }
    },
    {
        "name": "inspect_webcam",
        "description": "Capture a live frame from the workstation webcam and identify what object, label, document, or scene the user is holding or showing in front of the camera.",
        "parameters": {
            "prompt": "Question or what to inspect in the webcam view (e.g. 'What is this in my hand?')",
            "camera_index": "Optional webcam index (defaults to 0)"
        }
    },
    {
        "name": "toggle_gesture_mode",
        "description": "Turn webcam hand-gesture mouse/drag/zoom control ON or OFF so the user can point, click, double-click, drag clips, scroll, and zoom hands-free.",
        "parameters": {
            "active": "True to turn gesture mode ON, False to turn OFF, or omit to toggle",
            "camera_index": "Optional webcam index (defaults to 0)"
        }
    },
    {
        "name": "run_simulation_lab",
        "description": "Launch an isolated Build -> Mock Environment -> Multi-Persona Simulate -> Auto-Fix -> Report run in Docker/sandbox for apps, websites, or defensive hardening tools.",
        "parameters": {
            "goal": "What app, website, or defensive security tool to build and test in simulation",
            "max_rounds": "Optional maximum fix iterations (1-100, default 5)",
            "max_minutes": "Optional wall-clock budget in minutes (default 15, up to 720 for overnight runs)",
            "model": "Optional local Ollama model (default 'unleash-qlora:latest')",
            "strict_sandbox": "Optional bool: require Docker container isolation and fail closed if Docker is offline"
        }
    },
    {
        "name": "render_dashboard",
        "description": "Render an interactive multi-panel Study & Research Dashboard canvas (KPI metrics, comparison charts, study cards, and concept roadmap) whenever visual structure significantly helps the user.",
        "parameters": {
            "title": "Dashboard title",
            "subtitle": "Short description/tagline",
            "category": "Optional: 'study' | 'research' | 'comparison' | 'system'",
            "metrics": "Optional list of {label, value, note} KPI cards",
            "charts": "Optional list of {title, type: 'bar'|'progress', labels: [...], values: [...], unit}",
            "cards": "Optional list of {title, badge, body, bullets: [...]} flashcards/panels",
            "steps": "Optional list of {step, detail} visual roadmap stages",
            "custom_html": "Optional bespoke zero-CDN single-file HTML/CSS/JS interactive dashboard (only for Frontier or >=14B models; smaller models use metrics/charts/cards/steps)"
        }
    },
    {
        "name": "prepare_desktop_message",
        "description": "Preview-first Human-in-the-Loop workflow for any desktop messaging app: opens/focuses the app, searches the contact, and types the message draft WITHOUT pressing Enter until the user confirms.",
        "parameters": {
            "app_name": "Desktop messaging application name (e.g. 'WhatsApp', 'Telegram', 'Slack', 'Discord')",
            "recipient": "Contact or chat name to search in the app",
            "message": "Message text to draft in the chat box",
            "search_hotkey": "Optional search/switcher hotkey (defaults to 'ctrl+f'; use 'ctrl+k' for quick-switcher apps)"
        }
    },
    {
        "name": "desktop_move",
        "description": "Move the mouse cursor to absolute desktop coordinates (x, y).",
        "parameters": {
            "x": "Horizontal pixel coordinate",
            "y": "Vertical pixel coordinate"
        }
    },
    {
        "name": "desktop_scroll",
        "description": "Scroll the desktop mouse wheel up or down at the active location.",
        "parameters": {
            "direction": "Scroll direction: 'down' (default) or 'up'",
            "amount": "Scroll amount units (default 3)"
        }
    },
    {
        "name": "desktop_cursor_pos",
        "description": "Get current mouse cursor coordinates and primary display resolution.",
        "parameters": {}
    },
    {
        "name": "speak_aloud",
        "description": "Speak text out loud through the computer speakers (supports low-latency neural and resonant studio modes).",
        "parameters": {
            "text": "The sentence or response to speak aloud",
            "mode": "Optional override: 'work' (low-latency neural) or 'cinema' (resonant studio)"
        }
    },
    {
        "name": "set_voice_mode",
        "description": "Switch voice synthesis profile between 'work' mode (ultra-fast, low-latency neural) and 'cinema' mode (deep resonant studio timbre).",
        "parameters": {
            "mode": "Target mode: 'work' or 'cinema'"
        }
    },
    {
        "name": "get_voice_mode",
        "description": "Check current voice mode, audio settings, and engine status.",
        "parameters": {}
    },
    {
        "name": "configure_wake_word",
        "description": "Configure wake-word settings: enable/disable background wake word listening, set custom trigger phrases (e.g. 'assistant', 'computer'), and toggle wake chime.",
        "parameters": {
            "enabled": "Optional boolean: True to enable wake word, False to disable",
            "wake_words": "Optional list or comma-separated string of trigger words (e.g. 'assistant, computer')",
            "wake_sound": "Optional boolean: True to chime on wake"
        }
    },
    {
        "name": "remember_fact",
        "description": "Store a persistent fact, contact, preference, or relationship into the Long-Term Cognitive Knowledge Graph.",
        "parameters": {
            "content": "The fact or instruction to remember (e.g. 'Preferred default terminal is PowerShell Core')",
            "category": "Optional category: 'contact', 'preference', 'fact', 'event'",
            "importance": "Optional importance 1-10 (default 8)",
            "entity": "Optional entity name (e.g. 'Terminal', 'Workstation')",
            "relation": "Optional relationship (e.g. 'preferred_shell', 'project_lead')",
            "target": "Optional target entity (e.g. 'PowerShell Core')"
        }
    },
    {
        "name": "recall_memory",
        "description": "Search and retrieve facts, personal contacts, preferences, and time-filtered past events/full session transcripts from the Cognitive Knowledge Graph.",
        "parameters": {
            "query": "The person, tool, question, or time expression to recall (e.g. 'Dad', '2 days ago', 'auth bug')",
            "top_k": "Optional maximum results to return (default 5)",
            "days_ago": "Optional integer offset (0=today, 1=yesterday, 2=2 days ago) for timeline lookup",
            "start_date": "Optional ISO date string (YYYY-MM-DD) start bound",
            "end_date": "Optional ISO date string (YYYY-MM-DD) end bound",
            "include_details": "Optional boolean; set true when full verbatim session details/transcripts are needed"
        }
    },
    {
        "name": "forget_memory",
        "description": "Remove or redact a memory, contact, or rule from the Cognitive Knowledge Graph.",
        "parameters": {
            "item_type": "Type of item to delete: 'entity', 'relation', 'habit', 'episode', or 'raw'",
            "item_id": "The ID of the memory item to delete"
        }
    },
    {
        "name": "multi_hop_query",
        "description": "Perform multi-hop reasoning over the Semantic Knowledge Graph to discover indirect connections and relational chains (e.g. Varun -> AWS -> Cloud Migration).",
        "parameters": {
            "start_entity": "The starting entity name (e.g. 'User', 'Varun', 'AWS')",
            "max_hops": "Maximum relational hops to traverse (default 3, range 1-4)",
            "target_entity": "Optional target entity to find connecting paths to"
        }
    },
    {
        "name": "consolidate_memory",
        "description": "Trigger an autonomous 'sleep cycle' consolidation to deduplicate memories, resolve conflicting facts, and synthesize procedural habits.",
        "parameters": {}
    },
    {
        "name": "start_background_task",
        "description": "Spawn an asynchronous, unbounded daemon task that executes in the background while keeping the chat/voice stream 100% active.",
        "parameters": {
            "title": "Short descriptive title of the background task",
            "description": "Full details of what the task should accomplish",
            "steps": "Optional list or comma-separated stages of the task"
        }
    },
    {
        "name": "check_background_tasks",
        "description": "Check real-time telemetry, stage progression, and status of running or recent background daemon tasks.",
        "parameters": {
            "task_id": "Optional specific task_id to inspect. If omitted, lists all active running tasks."
        }
    },
    {
        "name": "control_background_task",
        "description": "Control a running background task: pause, resume, or cancel.",
        "parameters": {
            "task_id": "The ID of the daemon task to control",
            "action": "Action to perform: 'pause', 'resume', or 'cancel'"
        }
    },
    {
        "name": "set_project_permission_policy",
        "description": "Enforce persistent project-specific security rules (e.g. 'require_approval': True to always ask before executing in this project).",
        "parameters": {
            "project_name": "The project/workspace to apply the policy to",
            "policy_key": "The policy rule (e.g. 'require_approval', 'ask_every_time')",
            "value": "Value to set (default True)"
        }
    },
    {
        "name": "inspect_preflight_safety",
        "description": "Run cognitive pre-flight inspection on a command, package, or URL to check for typosquatting, obfuscation, or suspicious patterns.",
        "parameters": {
            "target": "The command, package name, or URL to inspect",
            "target_type": "Optional target type: 'command', 'package', or 'url' (auto-detected if omitted)"
        }
    },
    {
        "name": "find_files",
        "description": "Recursively locate files matching a glob or name pattern (e.g. '*.pdf', '*growth*', '*.csv') in any workspace or OS folder.",
        "parameters": {
            "dir_path": "Directory path to search (e.g. 'D:\\\\Reports', 'C:\\\\Users\\\\...\\\\Downloads', or '.')",
            "name_pattern": "Filename glob pattern (e.g. '*.pdf', '*invoice*')",
            "max_results": "Optional max matches to return (default 100)"
        }
    },
    {
        "name": "find_symbol_references",
        "description": "Find all definitions, imports, and cross-file references to a symbol across nested subdirectories.",
        "parameters": {
            "symbol": "Exact function, class, or variable name to locate",
            "dir_path": "Optional subdirectory filter (default '.')"
        }
    },
    {
        "name": "get_repo_map",
        "description": "Return a ranked AST signature and cross-file import map of the repository.",
        "parameters": {
            "max_chars": "Optional character budget (default 2500)"
        }
    },
    {
        "name": "semantic_code_search",
        "description": "Search the repository semantically over AST-chunked functions, classes, and methods (supports natural language queries and camelCase/snake_case matching).",
        "parameters": {
            "query": "Natural language question or concept/identifier query (e.g. 'how are JWT tokens verified')",
            "top_k": "Optional integer max results (default 8)",
            "language": "Optional language filter (e.g. 'python', 'typescript', 'go', 'rust')",
            "path_prefix": "Optional relative path prefix filter (e.g. 'backend/core')"
        }
    },
    {
        "name": "lsp_query",
        "description": "Query live persistent LSP daemon (pyright / typescript-language-server) for go-to-definition, find-references, or hover type info at a file line/column.",
        "parameters": {
            "path": "Relative file path in the project",
            "action": "LSP action: 'definition', 'references', or 'hover'",
            "line": "1-based line number (default 1)",
            "col": "1-based column number (default 1)"
        }
    },
    {
        "name": "pty_send_input",
        "description": "Send stdin input to a running interactive or background PTY session and read the immediate output delta.",
        "parameters": {
            "session_id": "Active PTY session ID (e.g. 'bg_1a2b3c' or 'default')",
            "text": "Input line or response to write to stdin",
            "append_newline": "Optional boolean (default true)",
            "wait_ms": "Optional integer milliseconds to wait for response (default 250)"
        }
    },
    {
        "name": "pty_read_output",
        "description": "Read non-blocking stdout/stderr output from an active or exited PTY session.",
        "parameters": {
            "session_id": "PTY session ID to inspect",
            "since_offset": "Optional integer character offset for incremental polling",
            "tail_lines": "Optional integer trailing lines to return when since_offset is omitted (default 120)"
        }
    },
    {
        "name": "pty_kill",
        "description": "Terminate a running PTY session and its entire child process tree.",
        "parameters": {
            "session_id": "PTY session ID to terminate"
        }
    },
    {
        "name": "board_publish_artifact",
        "description": "Publish a named shared artifact or status note onto the multi-agent SubagentBoard so peer or downstream subagents can read it.",
        "parameters": {
            "name": "Unique artifact key (e.g. 'api_contract', 'audit_findings')",
            "content": "Artifact content (text, JSON, or code)",
            "artifact_type": "Optional type: 'text', 'json', or 'code' (default 'text')",
            "note": "Optional short note to post to the shared board log"
        }
    },
    {
        "name": "board_read_board",
        "description": "Read the shared SubagentBoard tasks, dependencies, published artifacts, and coordinator notes for this project.",
        "parameters": {
            "artifact_name": "Optional specific artifact key to fetch"
        }
    },
    {
        "name": "read_document",
        "description": "Read and extract structured text or tables from PDF, CSV, Excel (.xlsx/.xls), Word (.docx), PowerPoint (.pptx), image (OCR), or text files.",
        "parameters": {
            "file_path": "Path to the document file",
            "start_page": "Optional 1-indexed start page for PDFs (default 1)",
            "end_page": "Optional 1-indexed end page for PDFs"
        }
    },
    {
        "name": "read_emails",
        "description": "Read recent or unread emails from the user's inbox via IMAP4_SSL using encrypted credentials.",
        "parameters": {
            "folder": "Mailbox folder name (default 'INBOX')",
            "unread_only": "Boolean: True for unread messages only (default True)",
            "query": "Optional keyword filter across sender, subject, or body",
            "limit": "Optional max emails to return (default 10)"
        }
    },
    {
        "name": "send_email",
        "description": "Send an email with optional file attachments via SMTP. Enforces a dry-run preview first unless confirm=True after explicit user confirmation.",
        "parameters": {
            "to": "Recipient email address or list of email addresses",
            "subject": "Email subject line",
            "body": "Plain-text email body",
            "attachments": "Optional list of file paths to attach",
            "confirm": "Boolean: set False first for dry-run preview; set True only after user confirms sending"
        }
    },
    {
        "name": "configure_email_credentials",
        "description": "Store SMTP/IMAP email address and app password encrypted at rest in the local AES-256-GCM Credential Vault.",
        "parameters": {
            "email_address": "User email address",
            "app_password": "Email app password / SMTP credential",
            "smtp_host": "Optional custom SMTP hostname",
            "imap_host": "Optional custom IMAP hostname"
        }
    }
]


def _attach_active_window_verification(res: Dict[str, Any]) -> Dict[str, Any]:
    """Attaches current foreground window metadata after UI mutations to prevent blind drift."""
    if not isinstance(res, dict):
        return res
    try:
        from backend.core.workstation_sensors import get_live_active_window
        win = get_live_active_window()
        if isinstance(win, dict):
            res["verified_active_window"] = {
                "title": win.get("title", ""),
                "process": win.get("process", ""),
            }
    except Exception:
        pass
    return res


def _prepare_desktop_message_hil(app_name: str, recipient: str, message: str, search_hotkey: str = "ctrl+f") -> Dict[str, Any]:
    """
    Generic preview-first messaging HIL workflow: focuses any desktop chat app,
    selects the searched contact, types the draft WITHOUT pressing Enter, and
    returns confirmation metadata for Voice HIL resume.
    """
    clean_app = str(app_name or "").strip()
    clean_rec = str(recipient or "").strip()
    clean_msg = str(message or "").strip()
    if not clean_app or not clean_rec or not clean_msg:
        return {"status": "error", "error": "app_name, recipient, and message are all required."}
    try:
        from backend.core.unleash_executive import launch_app
        from backend.core.vision_pilot import focus_window
        from backend.core.gui_pilot import desktop_hotkey, desktop_type

        focus_res = focus_window(clean_app)
        if not focus_res.get("success"):
            launch_app(clean_app)
            time.sleep(1.8)
            focus_res = focus_window(clean_app)
        if not focus_res.get("success"):
            return {"status": "error", "error": f"Could not open or focus '{clean_app}' window."}

        time.sleep(0.35)
        desktop_hotkey(str(search_hotkey or "ctrl+f").strip().lower())
        time.sleep(0.25)
        desktop_hotkey("ctrl+a")
        desktop_type(clean_rec, press_enter=False)
        time.sleep(0.8)
        desktop_hotkey("down")
        time.sleep(0.15)
        desktop_hotkey("enter")
        time.sleep(0.35)
        desktop_type(clean_msg, press_enter=False)

        out = {
            "status": "awaiting_confirmation",
            "confirmation_required": True,
            "pending_action": "desktop_message_send_enter",
            "target_app": clean_app,
            "recipient": clean_rec,
            "message": clean_msg,
            "reply": f"I selected {clean_rec} in {clean_app} and typed '{clean_msg}' without sending. Should I send it?",
        }
        return _attach_active_window_verification(out)
    except Exception as e:
        return {"status": "error", "error": f"Desktop message HIL prepare failed: {e}"}


def _parse_worktree_porcelain(status_stdout: str) -> Tuple[List[str], List[str]]:
    """Extracts (modified_or_added_paths, deleted_paths) from `git status --porcelain -uall`."""
    changed: List[str] = []
    deleted: List[str] = []
    for raw_ln in (status_stdout or "").splitlines():
        if len(raw_ln) < 4:
            continue
        xy = raw_ln[:2]
        body = raw_ln[3:].strip()
        if " -> " in body and ("R" in xy or "C" in xy):
            old_p, new_p = body.split(" -> ", 1)
            deleted.append(old_p.strip().strip('"'))
            changed.append(new_p.strip().strip('"'))
        elif "D" in xy:
            deleted.append(body.strip('"'))
        else:
            changed.append(body.strip('"'))
    return changed, deleted


def _three_way_merge_worktree_file(
    git_repo_root: Path,
    rel_f: str,
    src_f: Path,
    dst_f: Path,
) -> str:
    """
    Attempts a 3-way `git merge-file` when two worktree workers edit the same file.
    Returns: `'merged'` on clean merge (with `dst_f` updated), or `'conflict'` on true line conflict.
    """
    import shutil
    cflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    posix_rel = Path(rel_f).as_posix()
    show_proc = subprocess.run(
        ["git", "-C", str(git_repo_root), "show", f"HEAD:{posix_rel}"],
        capture_output=True,
        timeout=8.0,
        creationflags=cflags,
    )
    if show_proc.returncode != 0:
        try:
            if src_f.read_bytes() == dst_f.read_bytes():
                return "merged"
        except Exception:
            pass
        return "conflict"

    fd_base, tmp_base_p = tempfile.mkstemp(prefix="wt_base_", suffix=".tmp")
    fd_dst, tmp_dst_p = tempfile.mkstemp(prefix="wt_dst_", suffix=".tmp")
    fd_src, tmp_src_p = tempfile.mkstemp(prefix="wt_src_", suffix=".tmp")
    try:
        base_bytes = show_proc.stdout.replace(b"\r\n", b"\n")
        dst_raw = dst_f.read_bytes()
        had_crlf = b"\r\n" in dst_raw
        dst_bytes = dst_raw.replace(b"\r\n", b"\n")
        src_bytes = src_f.read_bytes().replace(b"\r\n", b"\n")

        with os.fdopen(fd_base, "wb") as fb:
            fb.write(base_bytes)
        with os.fdopen(fd_dst, "wb") as fd_f:
            fd_f.write(dst_bytes)
        with os.fdopen(fd_src, "wb") as fs:
            fs.write(src_bytes)

        merge_proc = subprocess.run(
            ["git", "merge-file", "-p", tmp_dst_p, tmp_base_p, tmp_src_p],
            capture_output=True,
            timeout=10.0,
            creationflags=cflags,
        )
        if merge_proc.returncode == 0:
            merged_out = merge_proc.stdout
            if had_crlf and b"\r\n" not in merged_out:
                merged_out = merged_out.replace(b"\n", b"\r\n")
            dst_f.write_bytes(merged_out)
            return "merged"
        return "conflict"
    finally:
        for p in (tmp_base_p, tmp_dst_p, tmp_src_p):
            try:
                os.unlink(p)
            except Exception:
                pass


def merge_worktree_results(git_repo_root: Path, wt_results: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[str], List[str]]:
    """
    Merges changed and deleted files from detached worktree subagents back into `git_repo_root`.
    Uses 3-way `git merge-file` when multiple workers modify the same file and syncs file deletions.
    Returns `(final_results, conflicts, auto_merged_files)`.
    """
    import shutil
    claimed_files: Dict[str, int] = {}
    conflicts: List[str] = []
    auto_merged: List[str] = []
    final_results: List[Dict[str, Any]] = []

    for r in wt_results:
        w_root = r.pop("_wt_root")
        merged_here: List[str] = []
        deleted_here: List[str] = []

        for rel_f in r.get("changed_files") or []:
            src_f = w_root / rel_f
            dst_f = git_repo_root / rel_f
            if not src_f.exists() or not src_f.is_file():
                continue
            if rel_f in claimed_files:
                merge_outcome = _three_way_merge_worktree_file(git_repo_root, rel_f, src_f, dst_f)
                if merge_outcome == "merged":
                    auto_merged.append(rel_f)
                    merged_here.append(rel_f)
                else:
                    conflicts.append(f"{rel_f} (workers #{claimed_files[rel_f]} & #{r['task_index']})")
                continue
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_f, dst_f)
            claimed_files[rel_f] = r["task_index"]
            merged_here.append(rel_f)

        for rel_d in r.get("deleted_files") or []:
            if rel_d in claimed_files:
                conflicts.append(f"{rel_d} (modified by #{claimed_files[rel_d]}, deleted by #{r['task_index']})")
                continue
            dst_d = git_repo_root / rel_d
            if dst_d.exists() and dst_d.is_file():
                try:
                    dst_d.unlink()
                    deleted_here.append(rel_d)
                except Exception:
                    pass

        r["merged_files"] = merged_here
        if deleted_here:
            r["deleted_files_synced"] = deleted_here
        final_results.append(r)

    return final_results, conflicts, auto_merged


def build_loop_guard_nudge(
    action: str,
    args: Optional[Dict[str, Any]],
    result: Optional[Dict[str, Any]],
    recent_action_sigs: List[str],
) -> Tuple[str, bool, str]:
    """
    Checks consecutive duplicate tool calls and builds actionable recovery guidance.
    - Triggers file-aware recovery on the 2nd identical read-only call (`list_dir`, `read_file`, etc.).
    - Triggers stronger 3-strike stall warning on >=3 identical calls of any tool.
    Returns `(nudge_text, should_clear_forward_progress, gate_detail)`.
    """
    if not recent_action_sigs:
        return "", False, ""

    tail_sig = recent_action_sigs[-1]
    repeat_count = 0
    for sig in reversed(recent_action_sigs):
        if sig == tail_sig:
            repeat_count += 1
        else:
            break

    read_discovery_tools = {
        "list_dir",
        "list_project_files",
        "read_file",
        "read_project_file",
        "search_files",
        "find_files",
        "find_symbol_references",
        "get_repo_map",
    }

    if repeat_count >= 3:
        return (
            f"\n\n[LOOP GUARD]: Repeated exact same tool call (`{action}`) {repeat_count} times. Change file/arguments or summarize the blocker.",
            True,
            f"Repeated {action} {repeat_count} times",
        )

    if repeat_count == 2 and action in read_discovery_tools:
        args_d = args if isinstance(args, dict) else {}
        res_d = result if isinstance(result, dict) else {}

        if action in ("list_dir", "list_project_files"):
            dir_arg = str(args_d.get("dir_path") or args_d.get("path") or ".").strip() or "."
            raw_items = res_d.get("items") or res_d.get("files") or []
            ignored = {"__pycache__", ".git", ".venv", "venv", "node_modules", ".pytest_cache"}
            candidates: List[str] = []
            for it in raw_items:
                if isinstance(it, dict):
                    name = str(it.get("path") or it.get("name") or "").strip()
                    kind = str(it.get("type") or "").lower()
                    if not name or name.rstrip("/\\") in ignored:
                        continue
                    label = f"{name}/" if kind == "dir" and not name.endswith(("/", "\\")) else name
                    candidates.append(label)
                elif isinstance(it, str):
                    nm = it.strip()
                    if nm and nm.rstrip("/\\") not in ignored:
                        candidates.append(nm)
                if len(candidates) >= 6:
                    break
            hint = f" and saw [{', '.join(candidates)}]" if candidates else ""
            return (
                f"\n\n[LOOP GUARD]: You already listed '{dir_arg}' twice{hint}. Do NOT call `{action}` again; call `read_file` or `find_symbol_references` on one of those files next.",
                True,
                f"Repeated {action}('{dir_arg}') 2 times",
            )

        if action in ("read_file", "read_project_file"):
            fp = str(args_d.get("file_path") or args_d.get("path") or "").strip() or "that file"
            return (
                f"\n\n[LOOP GUARD]: You already read '{fp}' twice with identical arguments. Apply your change with `edit_file`/`write_file`, inspect another file, or run `run_command` next.",
                True,
                f"Repeated {action}('{fp}') 2 times",
            )

        if action in ("search_files", "find_files", "find_symbol_references"):
            q = str(args_d.get("symbol") or args_d.get("query") or args_d.get("name_pattern") or "").strip()
            return (
                f"\n\n[LOOP GUARD]: You ran identical `{action}` twice ({q[:60]}). Open a matched file via `read_file` or try a different query.",
                True,
                f"Repeated {action} 2 times",
            )

        return (
            f"\n\n[LOOP GUARD]: You called `{action}` twice with identical arguments. Inspect a specific file or edit next.",
            True,
            f"Repeated {action} 2 times",
        )

    return "", False, ""


def dispatch_tool(tool_name: str, args: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
    """Dispatches a parsed tool call to its safe execution handler."""
    project_name = context.get("project_name", "default_project")
    model_scope = context.get("model", "global")

    tool_name = tool_name.strip()

    try:
        from backend.core.permission_controller import LocalPermissionController
        if LocalPermissionController.is_strict_sandbox_active():
            host_bypass_tools = (
                "run_host_cli", "host_cli", "run_host_command", "execute_host_command",
                "manage_background_task",
                "gui_computer_use", "computer_use",
                "desktop_click", "mouse_click", "click_desktop",
                "desktop_type", "keyboard_type", "type_desktop",
                "desktop_hotkey", "press_hotkey", "send_hotkey", "keyboard_shortcut",
                "desktop_move", "mouse_move", "move_cursor",
                "desktop_scroll", "scroll_desktop",
            )
            if tool_name in host_bypass_tools:
                return {
                    "status": "security_block",
                    "strict_sandbox": True,
                    "error": f"STRICT SANDBOX ACTIVE: Host OS/shell tool '{tool_name}' is blocked. Run isolated scripts via run_in_sandbox or run_terminal_command inside Docker.",
                }
    except Exception:
        pass

    if tool_name == "manage_subagent":
        from backend.core.subagent_runner import (
            spawn_subagent,
            list_subagents,
            get_subagent_status,
            kill_subagent,
        )
        act = str(args.get("action") or "list").strip().lower()
        if act == "spawn":
            return spawn_subagent(
                role=str(args.get("role") or "Helper Agent"),
                prompt=str(args.get("prompt") or ""),
                model=str(args.get("model") or model_scope),
                project_name=project_name,
                depth=int(context.get("depth") or 0),
            )
        if act == "status":
            return get_subagent_status(str(args.get("subagent_id") or ""))
        if act == "kill":
            return kill_subagent(str(args.get("subagent_id") or ""))
        if act == "list":
            return list_subagents()
        return {"status": "error", "error": f"Unknown manage_subagent action: {act}"}

    if tool_name == "manage_background_task":
        from backend.core.background_jobs import (
            start_background_job,
            get_background_job_status,
            list_background_jobs,
            send_background_job_input,
            kill_background_job,
        )
        act = str(args.get("action") or "list").strip().lower()
        if act == "start":
            return start_background_job(str(args.get("command") or ""), cwd=args.get("cwd"))
        if act == "status":
            return get_background_job_status(str(args.get("job_id") or ""), tail_lines=int(args.get("tail_lines") or 40))
        if act == "send_input":
            return send_background_job_input(str(args.get("job_id") or ""), str(args.get("input") or ""))
        if act == "kill":
            return kill_background_job(str(args.get("job_id") or ""))
        if act == "list":
            return list_background_jobs()
        return {"status": "error", "error": f"Unknown manage_background_task action: {act}"}

    if tool_name in ("write_project_file", "write_file", "create_file", "overwrite_file"):
        path = args.get("file_path") or args.get("path") or args.get("filename")
        content = args.get("content", "")
        if not path:
            return {"status": "error", "error": "Missing 'file_path' argument for write_project_file"}
        return write_project_file(project_name, str(path), str(content))

    elif tool_name in ("start_chunked_file", "start_file_chunk", "init_chunked_file"):
        path = args.get("file_path") or args.get("path") or args.get("filename")
        content = args.get("content", "")
        total = args.get("total_chunks")
        if not path:
            return {"status": "error", "error": "Missing 'file_path' argument for start_chunked_file"}
        return start_chunked_file(project_name, str(path), str(content), total)

    elif tool_name in ("append_project_file", "append_to_file", "append_file", "append_chunk_to_file", "append_chunk"):
        path = args.get("file_path") or args.get("path") or args.get("filename")
        content = args.get("content", "")
        is_final = bool(args.get("is_final", False))
        if not path:
            return {"status": "error", "error": "Missing 'file_path' argument for append_project_file"}
        return append_project_file(project_name, str(path), str(content), is_final)

    elif tool_name in ("edit_project_file", "patch_project_file", "edit_file"):
        path = args.get("file_path") or args.get("path") or args.get("filename")
        tgt = args.get("target") or args.get("target_code") or ""
        rep = args.get("replacement") or args.get("replacement_code") or ""
        if not path or not tgt:
            return {"status": "error", "error": "Missing 'file_path' or 'target' for edit_project_file"}
        return edit_project_file(project_name, str(path), str(tgt), str(rep))

    elif tool_name in ("get_project_tree", "workspace_tree", "tree"):
        return get_project_tree(project_name)

    elif tool_name in ("read_project_file", "read_file", "view_file"):
        target_proj = args.get("project_name") or args.get("project") or project_name
        path = args.get("file_path") or args.get("path") or args.get("filename")
        if not path:
            return {"status": "error", "error": "Missing 'file_path' argument for read_file"}
        s_line = args.get("start_line")
        e_line = args.get("end_line")
        return read_project_file(str(target_proj), str(path), start_line=s_line, end_line=e_line)

    elif tool_name in ("read_pdf", "extract_pdf", "read_document"):
        target_proj = args.get("project_name") or args.get("project") or project_name
        path = args.get("file_path") or args.get("path") or args.get("filename")
        if not path:
            return {"status": "error", "error": "Missing 'file_path' argument for read_document"}
        s_page = args.get("start_page")
        e_page = args.get("end_page")
        return read_document_file(
            str(target_proj),
            str(path),
            start_page=int(s_page) if s_page is not None else 1,
            end_page=int(e_page) if e_page is not None else None,
        )

    elif tool_name in ("list_dir", "list_directory", "ls", "dir"):
        d_path = args.get("dir_path") or args.get("path") or args.get("directory") or "."
        return list_dir(project_name, str(d_path))

    elif tool_name in ("search_files", "grep_search", "grep", "find_in_files"):
        q = args.get("query") or args.get("pattern") or args.get("q") or ""
        d_path = args.get("dir_path") or args.get("path") or args.get("directory") or "."
        f_pat = args.get("file_pattern") or args.get("glob") or None
        return search_files(project_name, str(q), dir_path=str(d_path), file_pattern=str(f_pat) if f_pat else None)

    elif tool_name in ("find_files", "glob_files", "locate_files"):
        d_path = args.get("dir_path") or args.get("path") or args.get("directory") or "."
        pat = args.get("name_pattern") or args.get("pattern") or args.get("glob") or "*"
        max_r = int(args.get("max_results") or 100)
        return find_files(project_name, dir_path=str(d_path), name_pattern=str(pat), max_results=max_r)

    elif tool_name in ("find_symbol_references", "find_references", "symbol_references"):
        sym = str(args.get("symbol") or args.get("name") or args.get("query") or "").strip()
        d_path = str(args.get("dir_path") or args.get("path") or ".")
        from backend.core.repo_intelligence import find_symbol_references
        return find_symbol_references(get_project_dir(sanitize_project_name(project_name)), sym, dir_path=d_path)

    elif tool_name in ("get_repo_map", "repo_map"):
        max_c = int(args.get("max_chars") or 2500)
        from backend.core.repo_intelligence import build_repo_map, index_workspace
        pdir = get_project_dir(sanitize_project_name(project_name))
        rmap = build_repo_map(pdir, max_chars=max(500, min(max_c, 8000)))
        idx_info = index_workspace(pdir)
        return {"status": "success", "total_files": idx_info["total_files"], "repo_map": rmap or "No indexed code files."}

    elif tool_name in ("semantic_code_search", "semantic_search", "code_search"):
        q = str(args.get("query") or args.get("q") or "").strip()
        if not q:
            return {"status": "error", "error": "Missing 'query' argument for semantic_code_search"}
        top_k = int(args.get("top_k") or args.get("limit") or 8)
        lang = args.get("language")
        prefix = args.get("path_prefix") or args.get("dir_path")
        use_emb = bool(args.get("use_embeddings", False))
        from backend.core.semantic_code_index import semantic_code_search
        pdir = get_project_dir(sanitize_project_name(project_name))
        res = semantic_code_search(pdir, q, top_k=top_k, language=lang, path_prefix=prefix, use_embeddings=use_emb)
        return {"status": "success", **res}

    elif tool_name in ("lsp_query", "goto_definition", "lsp"):
        rel_p = str(args.get("path") or args.get("file_path") or "").strip()
        if not rel_p:
            return {"status": "error", "error": "Missing 'path' argument for lsp_query"}
        act = str(args.get("action") or ("definition" if tool_name == "goto_definition" else "definition")).strip()
        line_no = int(args.get("line") or 1)
        col_no = int(args.get("col") or args.get("column") or 1)
        pdir = get_project_dir(sanitize_project_name(project_name))
        target = (pdir / rel_p).resolve()
        if pdir.resolve() not in target.parents and target != pdir.resolve():
            return {"status": "error", "error": "Path outside project workspace."}
        if not target.exists() or not target.is_file():
            return {"status": "error", "error": f"File '{rel_p}' not found."}
        from backend.core.lsp_client import get_lsp_manager
        return get_lsp_manager().lsp_query(pdir, target, action=act, line=line_no, col=col_no)

    elif tool_name in ("update_plan", "update_steps", "set_plan"):
        steps_arg = args.get("steps") or []
        return update_plan(project_name, steps_arg)

    elif tool_name in ("run_command", "run_shell", "powershell", "shell"):
        cmd = args.get("command") or args.get("cmd") or ""
        raw_cwd = args.get("cwd") or args.get("dir") or None
        timeout = int(args.get("timeout") or 30)
        session_id = str(args.get("session_id") or "").strip() or None
        background = bool(args.get("background", False))
        if not cmd:
            return {"status": "error", "error": "Missing 'command' argument for run_command"}

        clean_proj = sanitize_project_name(project_name)
        proj_dir = get_project_dir(clean_proj)
        is_bound_ws = (clean_proj in _CUSTOM_WORKSPACE_REGISTRY) or (
            proj_dir.exists() and any(proj_dir.iterdir())
        )

        # Resolve workspace jail root and explicit cwd override without wiping stateful `cd`
        explicit_cwd: Optional[str] = None
        workspace_root: Optional[str] = str(proj_dir.resolve()) if proj_dir.exists() else None

        if raw_cwd is not None:
            raw_cwd_s = str(raw_cwd).strip()
            if raw_cwd_s in ("", ".", "./", ".\\"):
                # Only treat '.' as an explicit initial cwd if no active persistent session exists yet
                from backend.core.pty_manager import get_pty_manager
                mgr = get_pty_manager()
                existing = [
                    s for s in mgr.list_sessions(clean_proj)
                    if s["session_id"] == (session_id or "default")
                ]
                if not existing and proj_dir.exists():
                    explicit_cwd = str(proj_dir.resolve())
            else:
                cand = Path(os.path.expanduser(raw_cwd_s))
                if not cand.is_absolute():
                    base_dir = proj_dir if proj_dir.exists() else Path.cwd()
                    explicit_cwd = str((base_dir / cand).resolve())
                else:
                    resolved_abs = cand.resolve()
                    if _validate_safe_os_path(resolved_abs) is None:
                        return {"status": "error", "error": f"SECURITY BLOCK: Execution directory '{raw_cwd_s}' is protected."}
                    explicit_cwd = str(resolved_abs)
                    # Unregistered default workspace with explicit safe directory -> jail to that directory
                    if not is_bound_ws:
                        workspace_root = explicit_cwd
        else:
            if proj_dir.exists() and any(proj_dir.iterdir()):
                # Let persistent session keep its own `cd` once started; initial session starts at proj_dir
                explicit_cwd = None

        from backend.core.pty_manager import get_pty_manager
        return get_pty_manager().run_command(
            project_name=clean_proj,
            command=str(cmd),
            cwd=explicit_cwd,
            workspace_root=workspace_root,
            timeout=timeout,
            session_id=session_id,
            background=background,
        )

    elif tool_name in ("pty_send_input", "send_pty_input"):
        sid = str(args.get("session_id") or "").strip()
        text = args.get("text") if args.get("text") is not None else args.get("input", "")
        if not sid:
            return {"status": "error", "error": "Missing 'session_id' argument for pty_send_input"}
        append_nl = True if args.get("append_newline") is None else bool(args.get("append_newline"))
        wait_ms = int(args.get("wait_ms") or 250)
        from backend.core.pty_manager import get_pty_manager
        return get_pty_manager().send_input(
            project_name=sanitize_project_name(project_name),
            session_id=sid,
            text=str(text),
            append_newline=append_nl,
            wait_ms=wait_ms,
        )

    elif tool_name in ("pty_read_output", "read_pty_output"):
        sid = str(args.get("session_id") or "").strip()
        if not sid:
            return {"status": "error", "error": "Missing 'session_id' argument for pty_read_output"}
        since_off = args.get("since_offset")
        tail_lines = int(args.get("tail_lines") or 120)
        from backend.core.pty_manager import get_pty_manager
        return get_pty_manager().read_output(
            project_name=sanitize_project_name(project_name),
            session_id=sid,
            since_offset=int(since_off) if since_off is not None else None,
            tail_lines=tail_lines,
        )

    elif tool_name in ("pty_kill", "kill_pty"):
        sid = str(args.get("session_id") or "").strip()
        if not sid:
            return {"status": "error", "error": "Missing 'session_id' argument for pty_kill"}
        from backend.core.pty_manager import get_pty_manager
        return get_pty_manager().kill_session(
            project_name=sanitize_project_name(project_name),
            session_id=sid,
        )

    elif tool_name in ("remember_preference", "remember_user_preference", "save_memory", "record_memory"):
        from backend.core.memory_manager import remember_preference
        cat = args.get("category", "fact")
        key = args.get("key", "note")
        val = args.get("value") or args.get("val") or args.get("content", "")
        if not val and args.get("text"):
            val = args.get("text")
        return remember_preference(str(cat), str(key), str(val))

    elif tool_name in ("recall_memory", "search_memory", "get_memory", "recall"):
        from backend.core.memory_pilot import recall_memory
        q = args.get("query") or args.get("q") or args.get("topic") or args.get("search") or ""
        k = int(args.get("top_k") or 5)
        days_ago = args.get("days_ago")
        start_date = args.get("start_date")
        end_date = args.get("end_date")
        include_details = bool(args.get("include_details", False))
        results = recall_memory(
            str(q),
            top_k=k,
            days_ago=days_ago,
            start_date=start_date,
            end_date=end_date,
            include_details=include_details,
        )
        return {"status": "success", "query": q, "empty": len(results) == 0, "results": results}

    elif tool_name == "list_project_files":
        return list_project_files(project_name)

    elif tool_name in ("delete_project_file", "delete_file", "remove_file", "unlink_file"):
        path = args.get("file_path") or args.get("path") or args.get("filename")
        if not path:
            return {"status": "error", "error": "Missing 'file_path' argument for delete_project_file"}
        return delete_project_file(project_name, str(path))

    elif tool_name in ("run_terminal_command", "execute_command", "terminal"):
        cmd = args.get("command") or args.get("cmd") or ""
        if not cmd:
            return {"status": "error", "error": "Missing 'command' argument for run_terminal_command"}
        return run_terminal_command(project_name, str(cmd))

    elif tool_name == "run_in_sandbox":
        code = args.get("code") or args.get("script") or ""
        lang = args.get("language") or args.get("lang") or "python"
        stdin_val = args.get("stdin_input")
        if not code:
            return {"status": "error", "error": "Missing 'code' argument for run_in_sandbox"}
        return run_in_sandbox(str(code), str(lang), stdin_val)

    elif tool_name == "search_knowledge_vault":
        q = args.get("query") or args.get("q") or ""
        if not q:
            return {"status": "error", "error": "Missing 'query' argument for search_knowledge_vault"}
        return search_knowledge_vault(str(q), model_scope=model_scope)

    elif tool_name in ("search_internet_dataset", "search_dataset", "internet_dataset"):
        q = args.get("query") or args.get("q") or ""
        if not q:
            return {"status": "error", "error": "Missing 'query' argument for search_internet_dataset"}
        return search_internet_dataset(str(q))

    elif tool_name in ("search_web_docs", "web_search", "search_web", "search_docs", "duckduckgo"):
        q = args.get("query") or args.get("q") or ""
        if not q:
            return {"status": "error", "error": "Missing 'query' argument for search_web_docs"}
        return search_web_docs(str(q), project_name=project_name)

    elif tool_name in ("verify_workspace_integrity", "verify_workspace", "check_integrity", "lint_workspace"):
        from backend.core.workspace_validator import validate_workspace
        return validate_workspace(project_name)

    elif tool_name in ("launch_application", "launch_app", "open_app", "start_app"):
        from backend.core.unleash_executive import launch_app
        app_name = args.get("app_name") or args.get("name") or args.get("app") or ""
        app_args = args.get("args") or args.get("arguments") or ""
        return launch_app(str(app_name), str(app_args) if app_args else None)

    elif tool_name in ("get_workstation_telemetry", "workstation_telemetry", "get_hardware_telemetry", "hardware_telemetry"):
        from backend.core.workstation_sensors import get_full_workstation_telemetry
        return get_full_workstation_telemetry()

    elif tool_name in ("get_current_time", "get_time", "current_time", "get_date", "current_date", "clock"):
        now = time.localtime()
        return {
            "status": "success",
            "current_time": time.strftime("%I:%M %p", now),
            "current_date": time.strftime("%A, %B %d, %Y", now),
            "timezone": time.strftime("%Z", now),
            "formatted": f"It is currently {time.strftime('%I:%M %p on %A, %B %d, %Y', now)}."
        }

    elif tool_name in ("open_browser_url", "open_url", "browse_url", "open_browser", "browse"):
        from backend.core.unleash_executive import open_browser_url
        url = args.get("url") or args.get("link") or args.get("target") or ""
        return open_browser_url(str(url))

    elif tool_name in ("system_control", "os_control", "sys_control", "hardware_telemetry"):
        from backend.core.unleash_executive import system_control
        action_val = args.get("action") or args.get("act") or args.get("command") or ""
        val = args.get("value") or args.get("val") or args.get("text") or None
        return system_control(str(action_val), str(val) if val is not None else None)

    elif tool_name in ("send_desktop_notification", "notify_user", "desktop_notification", "toast_notification", "notify"):
        from backend.core.unleash_executive import send_desktop_notification
        title = args.get("title") or "Unleash Unleash"
        message = args.get("message") or args.get("body") or args.get("msg") or ""
        return send_desktop_notification(str(title), str(message))

    elif tool_name in ("run_host_cli", "host_cli", "run_host_command", "execute_host_command"):
        from backend.core.unleash_executive import run_host_cli
        cmd = args.get("command") or args.get("cmd") or ""
        timeout = int(args.get("timeout") or 15)
        return run_host_cli(str(cmd), timeout=timeout)

    elif tool_name in ("browser_navigate", "web_navigate", "goto_url", "navigate_browser"):
        from backend.core.browser_pilot import browser_navigate
        url = args.get("url") or args.get("link") or ""
        headless = bool(args.get("headless", False))
        return browser_navigate(str(url), headless=headless)

    elif tool_name in ("browser_click", "web_click", "click_element"):
        from backend.core.browser_pilot import browser_click
        selector = args.get("selector") or ""
        text = args.get("text") or None
        return browser_click(str(selector), text=str(text) if text else None)

    elif tool_name in ("browser_type", "web_type", "type_text", "fill_form"):
        from backend.core.browser_pilot import browser_type
        selector = args.get("selector") or ""
        text = args.get("text") or args.get("value") or ""
        press_enter = bool(args.get("press_enter", False))
        return browser_type(str(selector), str(text), press_enter=press_enter)

    elif tool_name in ("browser_extract", "web_extract", "extract_page", "read_page"):
        from backend.core.browser_pilot import browser_extract
        selector = args.get("selector") or None
        max_chars = int(args.get("max_chars") or 4000)
        return browser_extract(selector=str(selector) if selector else None, max_chars=max_chars)

    elif tool_name in ("browser_screenshot", "web_screenshot", "take_screenshot"):
        from backend.core.browser_pilot import browser_screenshot
        fname = args.get("filename") or args.get("output_path") or None
        full_page = bool(args.get("full_page", False))
        return browser_screenshot(filename=str(fname) if fname else None, full_page=full_page)

    elif tool_name in ("browser_search_and_read", "web_search_and_read", "deep_web_search"):
        from backend.core.browser_pilot import browser_search_and_read
        q = args.get("query") or args.get("q") or ""
        num_res = int(args.get("num_results") or 3)
        return browser_search_and_read(str(q), num_results=num_res)

    elif tool_name in ("browser_scroll", "scroll_page", "page_scroll"):
        from backend.core.browser_pilot import browser_scroll
        dir_val = args.get("direction") or "down"
        amt = int(args.get("amount") or 800)
        return browser_scroll(direction=str(dir_val), amount=amt)

    elif tool_name in ("browser_close", "close_browser"):
        from backend.core.browser_pilot import browser_close
        return browser_close()

    elif tool_name in ("gui_computer_use", "computer_use"):
        from backend.core.gui_pilot import execute_self_healing_gui_action
        act = str(args.get("action") or "click").strip().lower()
        target_arg = args.get("target")
        return execute_self_healing_gui_action(
            action=act,
            target=str(target_arg) if target_arg else None,
            text=str(args.get("text") or ""),
            key=str(args.get("key") or ""),
            x=int(args["x"]) if args.get("x") is not None else None,
            y=int(args["y"]) if args.get("y") is not None else None,
            window_title=str(args["window_title"]) if args.get("window_title") else None,
            amount=int(args.get("amount")) if args.get("amount") is not None else -3,
            press_enter=bool(args.get("press_enter", False)),
            clear_existing=bool(args.get("clear_existing", False)),
        )

    elif tool_name in ("inspect_desktop_ui", "list_ui_elements", "ui_tree"):
        from backend.core.gui_pilot import list_ui_elements
        wt = args.get("window_title")
        lim = int(args.get("limit") or 35)
        return list_ui_elements(window_title=str(wt) if wt else None, limit=lim)

    elif tool_name in ("generate_image", "create_image", "draw_image"):
        from backend.core.image_gen import generate_image as _gen_img
        refs = args.get("reference_images")
        if isinstance(refs, str) and refs.strip():
            refs = [refs.strip()]
        elif not isinstance(refs, list):
            refs = None
        return _gen_img(
            prompt=str(args.get("prompt") or ""),
            aspect_ratio=str(args.get("aspect_ratio") or "1:1"),
            reference_images=refs,
            provider=args.get("provider"),
            model_name=model_scope if model_scope != "global" else None,
        )

    elif tool_name == "list_connected_accounts":
        from backend.core import account_hub
        return {"status": "ok", "accounts": account_hub.list_accounts()}

    elif tool_name == "watch_account":
        from backend.core import account_hub
        act = str(args.get("action") or "list").strip().lower()
        if act == "list":
            return {"status": "ok", **account_hub.list_watchers()}
        if act == "add":
            try:
                w = account_hub.upsert_watcher({
                    "account_id": args.get("account_id") or "",
                    "label": args.get("label") or "",
                    "endpoint_or_folder": args.get("endpoint_or_folder") or "",
                    "contains": args.get("contains") or "",
                    "sender_filter": args.get("sender_filter") or "",
                    "interval_sec": args.get("interval_sec") or 900,
                    "one_shot": bool(args.get("one_shot", True)),
                    "enabled": True,
                })
                return {"status": "ok", "watcher": w}
            except ValueError as exc:
                return {"status": "error", "error": str(exc)}
        wid = str(args.get("watch_id") or "").strip()
        if act == "check_now":
            return account_hub.run_watcher_check(wid)
        if act in ("pause", "resume"):
            updated = account_hub.update_watcher_enabled(wid, enabled=(act == "resume"))
            return {"status": "ok", "watcher": updated} if updated else {"status": "error", "error": f"Watcher '{wid}' not found."}
        if act == "delete":
            return {"status": "ok", "deleted": wid} if account_hub.delete_watcher(wid) else {"status": "error", "error": f"Watcher '{wid}' not found."}
        return {"status": "error", "error": f"Unknown watch_account action '{act}'."}

    elif tool_name == "queue_account_action":
        from backend.core import account_hub
        try:
            payload_arg = args.get("payload")
            if isinstance(payload_arg, str) and payload_arg.strip():
                try:
                    payload_arg = json.loads(payload_arg)
                except Exception:
                    payload_arg = {}
            rec = account_hub.queue_write_action(
                account_id=str(args.get("account_id") or ""),
                summary=str(args.get("summary") or ""),
                method=str(args.get("method") or "POST"),
                path=str(args.get("path") or ""),
                payload=payload_arg if isinstance(payload_arg, dict) else {},
            )
            return {
                "status": "pending_approval",
                "message": "Queued for your 1-click approval in Settings -> Connected Accounts. Nothing was sent yet.",
                "action": rec,
            }
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}

    elif tool_name in ("media_edit", "edit_video", "ffmpeg_edit"):
        from backend.core.media_tools import edit_media
        op = str(args.get("operation") or "probe").strip().lower()
        in_p = str(args.get("input_path") or args.get("file_path") or "").strip()
        if not in_p:
            return {"status": "error", "error": "Missing 'input_path' for media_edit."}
        out_p = args.get("output_path")
        return edit_media(
            project_name=project_name,
            operation=op,
            input_path=in_p,
            resolve_path_fn=resolve_safe_project_path,
            output_path=str(out_p) if out_p else None,
            start_sec=float(args["start_sec"]) if args.get("start_sec") is not None else None,
            end_sec=float(args["end_sec"]) if args.get("end_sec") is not None else None,
            duration_sec=float(args["duration_sec"]) if args.get("duration_sec") is not None else None,
            speed_factor=float(args["speed_factor"]) if args.get("speed_factor") is not None else None,
            audio_format=str(args.get("audio_format") or "mp3"),
        )

    elif tool_name in ("capture_desktop_screen", "capture_screen", "capture_desktop", "take_desktop_screenshot", "screen_capture"):
        from backend.core.vision_pilot import capture_desktop
        fname = args.get("filename") or args.get("output_filename") or None
        region = args.get("region") or None
        return capture_desktop(output_filename=str(fname) if fname else None, region=region)

    elif tool_name in ("capture_camera_photo", "take_photo", "webcam_photo", "snap_photo"):
        from backend.core.vision_pilot import capture_camera_photo
        fname = args.get("filename") or args.get("output_filename") or None
        cam_idx = args.get("camera_index")
        return capture_camera_photo(
            output_filename=str(fname) if fname else None,
            camera_index=int(cam_idx) if cam_idx is not None else None,
        )

    elif tool_name in ("inspect_webcam", "look_webcam", "identify_webcam_object"):
        from backend.core.visual_inspector import inspect_webcam_on_demand
        q_p = str(args.get("prompt") or "What is this object in front of the camera?")
        cam_idx = args.get("camera_index")
        return inspect_webcam_on_demand(
            prompt=q_p,
            camera_index=int(cam_idx) if cam_idx is not None else None,
        )

    elif tool_name in ("toggle_gesture_mode", "gesture_mode", "hand_gesture_control"):
        from backend.core.gesture_pilot import start_gesture_mode, stop_gesture_mode, toggle_gesture_mode
        active_val = args.get("active")
        cam_idx = args.get("camera_index")
        if active_val is None:
            return toggle_gesture_mode()
        if str(active_val).strip().lower() in ("true", "1", "yes", "on"):
            return start_gesture_mode(camera_index=int(cam_idx) if cam_idx is not None else None)
        return stop_gesture_mode()

    elif tool_name in ("run_simulation_lab", "simulation_lab", "sim_lab"):
        from backend.core.sim_lab import start_simulation_lab_async
        return start_simulation_lab_async(
            goal=str(args.get("goal") or ""),
            max_rounds=int(args.get("max_rounds") or 5),
            max_minutes=float(args.get("max_minutes") or 15.0),
            model=str(args.get("model") or "unleash-qlora:latest"),
            strict_sandbox=str(args.get("strict_sandbox") or "").strip().lower() in ("true", "1", "yes"),
        )

    elif tool_name in ("render_dashboard", "create_dashboard", "build_study_dashboard"):
        from backend.core.dashboard_engine import save_dashboard_spec
        saved = save_dashboard_spec(args)
        return {
            "status": "success",
            "message": f"Interactive dashboard '{saved['title']}' rendered.",
            "dashboard": saved,
            "dashboard_url": f"/api/dashboard/view/{saved['id']}",
        }

    elif tool_name in ("list_open_windows", "get_open_windows", "list_windows", "inspect_windows"):
        from backend.core.vision_pilot import list_open_windows
        return list_open_windows()

    elif tool_name in ("focus_window", "activate_window", "switch_to_window", "bring_window_to_front"):
        from backend.core.vision_pilot import focus_window
        target = args.get("title") or args.get("target") or args.get("window_title") or args.get("pid") or ""
        return _attach_active_window_verification(focus_window(str(target)))

    elif tool_name in ("prepare_desktop_message", "draft_desktop_message", "prepare_message"):
        return _prepare_desktop_message_hil(
            app_name=str(args.get("app_name") or args.get("app") or ""),
            recipient=str(args.get("recipient") or args.get("to") or args.get("contact") or ""),
            message=str(args.get("message") or args.get("text") or ""),
            search_hotkey=str(args.get("search_hotkey") or "ctrl+f"),
        )

    elif tool_name in ("analyze_screen_vision", "screen_vision", "inspect_screen", "analyze_screen", "read_screen"):
        from backend.core.vision_pilot import analyze_screen_vision
        from backend.core.prompt_injection_guard import wrap_untrusted_content
        img_path = args.get("image_path") or args.get("path") or None
        prompt_val = args.get("prompt") or args.get("question") or None
        region = args.get("region") or None
        res = analyze_screen_vision(image_path=str(img_path) if img_path else None, prompt=str(prompt_val) if prompt_val else None, region=region)
        if isinstance(res, dict) and res.get("analysis"):
            res["analysis"] = wrap_untrusted_content(str(res["analysis"]), source="screen_vision")
        return res

    elif tool_name in ("read_scrollable_screen", "scroll_and_read_screen", "capture_scrollable_screen"):
        from backend.core.vision_pilot import read_scrollable_screen
        from backend.core.prompt_injection_guard import wrap_untrusted_content
        prompt_val = args.get("prompt") or args.get("question") or None
        w_title = args.get("window_title") or args.get("window") or None
        max_sc = int(args.get("max_scrolls") if args.get("max_scrolls") is not None else 3)
        sc_amt = int(args.get("scroll_amount") if args.get("scroll_amount") is not None else 5)
        direction = str(args.get("direction") or "down")
        extract_mode = str(args.get("extract_mode") or "auto")
        region = args.get("region") or None
        res = read_scrollable_screen(
            prompt=str(prompt_val) if prompt_val else None,
            max_scrolls=max_sc,
            scroll_amount=sc_amt,
            window_title=str(w_title) if w_title else None,
            region=region,
            direction=direction,
            extract_mode=extract_mode,
        )
        if isinstance(res, dict) and res.get("analysis"):
            res["analysis"] = wrap_untrusted_content(str(res["analysis"]), source="scrollable_screen")
        return res

    elif tool_name in ("desktop_click", "mouse_click", "click_desktop"):
        from backend.core.gui_pilot import desktop_click
        x = args.get("x")
        y = args.get("y")
        btn = args.get("button", "left")
        clicks = int(args.get("clicks") or 1)
        return _attach_active_window_verification(desktop_click(x=int(x) if x is not None else None, y=int(y) if y is not None else None, button=str(btn), clicks=clicks))

    elif tool_name in ("desktop_type", "keyboard_type", "type_desktop"):
        from backend.core.gui_pilot import desktop_type
        txt = args.get("text") or args.get("content") or ""
        p_enter = bool(args.get("press_enter", False))
        return _attach_active_window_verification(desktop_type(str(txt), press_enter=p_enter))

    elif tool_name in ("desktop_hotkey", "press_hotkey", "send_hotkey", "keyboard_shortcut"):
        from backend.core.gui_pilot import desktop_hotkey
        k = args.get("keys") or args.get("hotkey") or args.get("shortcut") or ""
        return _attach_active_window_verification(desktop_hotkey(str(k)))

    elif tool_name in ("desktop_move", "mouse_move", "move_cursor"):
        from backend.core.gui_pilot import desktop_move
        x = int(args.get("x", 0))
        y = int(args.get("y", 0))
        return desktop_move(x, y)

    elif tool_name in ("desktop_scroll", "scroll_desktop"):
        from backend.core.gui_pilot import desktop_scroll
        amt = int(args.get("amount") or 3)
        direct = args.get("direction", "down")
        return desktop_scroll(amount=amt, direction=str(direct))

    elif tool_name in ("desktop_cursor_pos", "get_cursor_position", "cursor_position"):
        from backend.core.gui_pilot import desktop_cursor_pos
        return desktop_cursor_pos()

    elif tool_name in ("list_ui_elements", "inspect_ui_elements", "ui_tree"):
        from backend.core.gui_pilot import list_ui_elements
        w_title = args.get("window_title") or args.get("window") or None
        lim = int(args.get("limit") or 25)
        return list_ui_elements(window_title=str(w_title) if w_title else None, limit=lim)

    elif tool_name in ("speak_aloud", "speak", "say_aloud", "talk", "tts_speak"):
        from backend.core.voice_pilot import speak_aloud
        txt = args.get("text") or args.get("message") or args.get("content") or ""
        v_mode = args.get("mode") or None
        return speak_aloud(str(txt), mode=v_mode)

    elif tool_name in ("set_voice_mode", "switch_voice_mode", "change_voice_mode"):
        from backend.core.voice_pilot import set_voice_mode
        m = args.get("mode") or "work"
        return set_voice_mode(str(m))

    elif tool_name in ("get_voice_mode", "check_voice_mode", "voice_status"):
        from backend.core.voice_pilot import get_voice_mode, load_voice_config
        cfg = load_voice_config()
        return {"success": True, "mode": cfg.get("mode"), "config": cfg}

    elif tool_name in ("configure_wake_word", "set_wake_word", "update_wake_word"):
        from backend.core.voice_pilot import update_voice_config, load_voice_config
        updates = {}
        if "enabled" in args and args["enabled"] is not None:
            updates["wake_word_enabled"] = bool(args["enabled"])
        if "wake_words" in args and args["wake_words"]:
            ww = args["wake_words"]
            if isinstance(ww, str):
                ww = [w.strip().lower() for w in ww.split(",") if w.strip()]
            updates["wake_words"] = ww
        if "wake_sound" in args and args["wake_sound"] is not None:
            updates["wake_sound"] = bool(args["wake_sound"])
        if updates:
            cfg = update_voice_config(updates)
        else:
            cfg = load_voice_config()
        return {"success": True, "message": f"Wake word config updated. Enabled: {cfg.get('wake_word_enabled')}, Trigger words: {cfg.get('wake_words')}", "config": cfg}

    elif tool_name in ("remember_fact", "remember", "memorize_fact", "save_memory"):
        from backend.core.memory_pilot import remember_fact
        cnt = args.get("content") or args.get("fact") or args.get("text") or ""
        cat = args.get("category") or "fact"
        imp = int(args.get("importance") or 8)
        ent = args.get("entity") or None
        rel = args.get("relation") or None
        tgt = args.get("target") or None
        return remember_fact(content=str(cnt), category=str(cat), importance=imp, entity=ent, relation=rel, target=tgt)

    elif tool_name in ("forget_memory", "forget", "delete_memory"):
        from backend.core.memory_pilot import delete_memory
        itype = args.get("item_type") or "raw"
        iid = int(args.get("item_id") or args.get("id") or 0)
        return delete_memory(str(itype), iid)

    elif tool_name in ("multi_hop_query", "graph_reasoning", "multi_hop_reasoning"):
        from backend.core.memory_pilot import query_multi_hop_relations, find_entity_path
        start = str(args.get("start_entity") or args.get("entity") or args.get("source") or "").strip()
        target = str(args.get("target_entity") or args.get("target") or "").strip()
        hops = int(args.get("max_hops") or 3)
        if target:
            paths = find_entity_path(start, target, max_hops=hops)
            return {"status": "success", "start": start, "target": target, "paths": paths}
        else:
            chains = query_multi_hop_relations(start, max_hops=hops)
            return {"status": "success", "start": start, "chains": chains}

    elif tool_name in ("consolidate_memory", "sleep_cycle_consolidation", "consolidate_memories"):
        from backend.core.memory_pilot import run_sleep_cycle_consolidation
        return run_sleep_cycle_consolidation()

    elif tool_name in ("start_background_task", "spawn_daemon_task", "run_in_background"):
        from backend.core.wake_word_listener import dispatch_complex_background_task
        t_desc = str(args.get("description") or args.get("title") or args.get("name") or "").strip()
        if not t_desc:
            return {"status": "error", "error": "Missing task description for start_background_task."}
        reply_msg = dispatch_complex_background_task(t_desc)
        return {"status": "success", "message": reply_msg}

    elif tool_name in ("check_background_tasks", "get_background_tasks", "list_background_tasks"):
        from backend.core.task_daemon import get_task_status, list_active_tasks, list_all_tasks
        t_id = args.get("task_id")
        if t_id:
            status = get_task_status(str(t_id))
            if not status:
                return {"status": "error", "error": f"Daemon task '{t_id}' not found."}
            return {"status": "success", "task": status}
        else:
            actives = list_active_tasks()
            return {"status": "success", "active_count": len(actives), "tasks": actives}

    elif tool_name in ("control_background_task", "pause_background_task", "cancel_background_task"):
        from backend.core.task_daemon import pause_task, resume_task, cancel_task
        t_id = str(args.get("task_id") or "").strip()
        act = str(args.get("action") or "pause").strip().lower()
        if act == "pause":
            return pause_task(t_id)
        elif act == "resume":
            return resume_task(t_id)
        elif act in ("cancel", "stop", "abort"):
            return cancel_task(t_id)
        else:
            return {"status": "error", "error": f"Unknown action '{act}'. Use 'pause', 'resume', or 'cancel'."}

    elif tool_name in ("set_project_permission_policy", "set_project_policy"):
        from backend.core.permission_controller import LocalPermissionController
        p_name = str(args.get("project_name") or project_name).strip()
        p_key = str(args.get("policy_key") or "require_approval").strip()
        p_val = args.get("value", True)
        return LocalPermissionController.set_project_policy(p_name, p_key, p_val)

    elif tool_name in ("inspect_preflight_safety", "inspect_safety"):
        from backend.core.preflight_inspector import inspect_command_safety, inspect_package_safety, inspect_url_safety
        tgt = str(args.get("target") or "").strip()
        t_type = str(args.get("target_type") or "").strip().lower()
        if t_type == "package" or (not t_type and not (" " in tgt or "://" in tgt)):
            return inspect_package_safety(tgt)
        elif t_type == "url" or "://" in tgt:
            return inspect_url_safety(tgt)
        else:
            return inspect_command_safety(tgt)

    elif tool_name in ("read_emails", "check_emails", "fetch_emails", "list_emails"):
        from backend.core.comms_tools import read_emails
        return read_emails(
            folder=str(args.get("folder") or "INBOX"),
            unread_only=bool(args.get("unread_only", True)),
            query=args.get("query"),
            limit=int(args.get("limit") or 10),
        )

    elif tool_name in ("send_email", "send_mail", "email_send"):
        from backend.core.comms_tools import send_email
        return send_email(
            to=args.get("to") or args.get("recipient") or "",
            subject=str(args.get("subject") or ""),
            body=str(args.get("body") or args.get("message") or ""),
            attachments=args.get("attachments"),
            cc=args.get("cc"),
            confirm=bool(args.get("confirm", False)),
            project_name=project_name,
        )

    elif tool_name in ("configure_email_credentials", "configure_email_vault"):
        from backend.core.comms_tools import configure_email_credentials
        return configure_email_credentials(
            email_address=str(args.get("email_address") or args.get("email") or ""),
            app_password=str(args.get("app_password") or args.get("password") or ""),
            smtp_host=args.get("smtp_host"),
            smtp_port=args.get("smtp_port"),
            imap_host=args.get("imap_host"),
            imap_port=args.get("imap_port"),
        )

    elif tool_name in ("schedule_resume", "wait_and_resume"):
        from backend.core.task_daemon import schedule_resume_job
        delay_sec = float(args.get("seconds") or args.get("delay_seconds") or 10.0)
        resume_prompt = str(args.get("prompt") or args.get("resume_prompt") or args.get("reason") or "Check progress and continue.")
        res = schedule_resume_job(
            project_name=sanitize_project_name(project_name),
            delay_seconds=delay_sec,
            resume_prompt=resume_prompt,
            model=str(context.get("model") or ""),
            auto_resume=bool(args.get("auto_resume", True)),
        )
        res["park_turn"] = bool(args.get("park_turn", True))
        return res

    elif tool_name in ("run_background_command", "run_async_command"):
        cmd = str(args.get("command") or args.get("cmd") or "").strip()
        if not cmd:
            return {"status": "error", "error": "Missing 'command' argument for run_background_command"}
        cwd = args.get("cwd") or args.get("dir") or None
        if not cwd:
            proj_dir = get_project_dir(sanitize_project_name(project_name))
            if proj_dir.exists():
                cwd = str(proj_dir)
        else:
            cwd = str(resolve_safe_project_path(project_name, str(cwd)))
        from backend.core.sandbox import evaluate_command_impact
        impact = evaluate_command_impact(cmd)
        if impact.get("blocked") or impact.get("requires_confirmation") or str(impact.get("risk", "")).upper() in ("HIGH", "CRITICAL"):
            reason = impact.get("reason") or impact.get("warning") or "High-risk command"
            return {
                "status": "error",
                "error": f"SECURITY BLOCK: Blocked unsafe background command ({reason})",
            }
        from backend.core.task_daemon import run_background_command_job
        res = run_background_command_job(
            command=cmd,
            cwd=cwd or ".",
            project_name=sanitize_project_name(project_name),
            model=str(context.get("model") or ""),
            auto_resume=bool(args.get("auto_resume", True)),
        )
        res["park_turn"] = bool(args.get("park_turn", False))
        return res

    elif tool_name in ("check_async_jobs", "async_jobs_status"):
        from backend.core.task_daemon import check_async_jobs
        j_id = args.get("job_id")
        return check_async_jobs(
            project_name=None if j_id else sanitize_project_name(project_name),
            job_id=str(j_id) if j_id else None,
        )

    elif tool_name in ("board_publish_artifact", "publish_board_artifact"):
        from backend.core.subagent_board import get_subagent_board
        clean_p = sanitize_project_name(project_name)
        board = get_subagent_board(clean_p)
        art_name = str(args.get("name") or args.get("artifact_name") or "").strip()
        if not art_name:
            return {"status": "error", "error": "Missing 'name' for board_publish_artifact."}
        author = str(args.get("author") or f"agent_depth_{context.get('_subagent_depth', 0)}")
        art = board.publish_artifact(
            name=art_name,
            content=args.get("content", ""),
            author=author,
            artifact_type=str(args.get("artifact_type") or "text"),
        )
        if args.get("note"):
            board.post_note(author, str(args["note"]))
        return {"status": "success", "artifact": art}

    elif tool_name in ("board_read_board", "read_subagent_board"):
        from backend.core.subagent_board import get_subagent_board
        clean_p = sanitize_project_name(project_name)
        board = get_subagent_board(clean_p)
        art_name = str(args.get("artifact_name") or args.get("name") or "").strip()
        if art_name:
            art = board.read_artifact(art_name)
            if art is None:
                return {"status": "error", "error": f"Artifact '{art_name}' not found on SubagentBoard."}
            return {"status": "success", "artifact": art}
        return {"status": "success", "board": board.snapshot()}

    elif tool_name in ("run_subagent_tasks", "fanout_subagents"):
        raw_tasks = args.get("tasks") or args.get("subtasks") or []
        if isinstance(raw_tasks, str):
            raw_tasks = [t.strip() for t in raw_tasks.splitlines() if t.strip()]
        if not isinstance(raw_tasks, list) or not raw_tasks:
            return {"status": "error", "error": "Provide a non-empty list of 'tasks' for run_subagent_tasks."}
        depth = int(context.get("_subagent_depth") or 0)
        max_depth = int(args.get("max_depth") or context.get("_max_subagent_depth") or 1)
        if depth >= max(1, min(max_depth, 2)):
            return {"status": "error", "error": f"Nested subagent recursion is blocked (max depth={max_depth})."}

        from backend.core.adaptive_tier import probe_active_compute_tier
        from backend.core.agent_engine import run_agentic_react_loop
        from backend.core.subagent_board import get_subagent_board

        active_model = str(args.get("model") or context.get("model") or "qwen2.5-coder:7b")
        tier = probe_active_compute_tier(model_name=active_model)
        can_parallel = bool(tier.get("is_cloud")) or float(tier.get("vram_free_gb") or tier.get("vram_gb") or 0.0) >= 12.0
        req_parallel = args.get("parallel")
        use_parallel = bool(req_parallel) if req_parallel is not None else can_parallel
        if not can_parallel:
            use_parallel = False

        # Normalize either flat string prompts or structured DAG task specs {id, task/prompt, depends_on}
        task_specs: List[Dict[str, Any]] = []
        has_dag_deps = False
        for idx, raw_item in enumerate(raw_tasks[:6]):
            if isinstance(raw_item, dict):
                prompt_txt = str(raw_item.get("task") or raw_item.get("prompt") or "").strip()
                if not prompt_txt:
                    continue
                tid = str(raw_item.get("id") or f"task_{idx + 1}").strip()
                deps = [str(d).strip() for d in (raw_item.get("depends_on") or []) if str(d).strip()]
                if deps:
                    has_dag_deps = True
                task_specs.append({"id": tid, "prompt": prompt_txt, "depends_on": deps})
            else:
                prompt_txt = str(raw_item).strip()
                if prompt_txt:
                    task_specs.append({"id": f"task_{idx + 1}", "prompt": prompt_txt, "depends_on": []})
        if not task_specs:
            return {"status": "error", "error": "Provide at least one non-empty sub-task."}

        scoped_tasks = [s["prompt"] for s in task_specs]
        clean_p = sanitize_project_name(project_name)
        ws_dir = str(get_project_dir(clean_p))
        sub_max_steps = max(4, min(int(args.get("max_steps") or 8), 12))
        board = get_subagent_board(clean_p)
        batch_ids = set()
        for spec in task_specs:
            board.upsert_task(spec["id"], spec["prompt"], depends_on=spec["depends_on"], status="pending")
            batch_ids.add(spec["id"])

        _write_intent_re = re.compile(r"\b(write|edit|create|implement|fix|refactor|modify|update|build|patch|add)\b", re.IGNORECASE)
        wants_isolated_writes = bool(args.get("isolate_writes")) or any(_write_intent_re.search(t) for t in scoped_tasks)

        git_repo_root: Optional[Path] = None
        if (not has_dag_deps) and use_parallel and len(scoped_tasks) > 1 and wants_isolated_writes:
            try:
                g_chk = subprocess.run(
                    ["git", "-C", ws_dir, "rev-parse", "--show-toplevel"],
                    capture_output=True, text=True, timeout=3.0,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                if g_chk.returncode == 0 and g_chk.stdout.strip():
                    git_repo_root = Path(g_chk.stdout.strip()).resolve()
            except Exception:
                git_repo_root = None

        def _exec_sub(idx_spec, override_ws: Optional[str] = None):
            idx, spec = idx_spec
            tid = spec["id"]
            sub_prompt = spec["prompt"]
            deps = spec.get("depends_on") or []
            target_ws = override_ws or ws_dir
            sub_proj = clean_p
            if override_ws:
                sub_proj = sanitize_project_name(f"{clean_p}_wt_{idx + 1}")
                register_custom_workspace(sub_proj, target_ws)

            board.update_task_status(tid, "in_progress", owner=f"subagent_{idx + 1}")
            upstream_ctx = board.format_upstream_context(deps)
            ctx_block = f"\n\n=== SHARED SUBAGENT BOARD CONTEXT ===\n{upstream_ctx}\n" if upstream_ctx else ""
            scoped_prompt = f"[SUBAGENT #{idx + 1} ({tid}) | WORKSPACE: {target_ws}]{ctx_block}\n{sub_prompt}"

            sub_res = run_agentic_react_loop(
                model=active_model,
                user_prompt=scoped_prompt,
                project_name=sub_proj,
                max_steps=sub_max_steps,
                agent_mode="frontier",
                token_saver=bool(context.get("token_saver", False)),
                _subagent_depth=depth + 1,
            )
            ok = sub_res.get("status") != "error"
            reply_txt = (sub_res.get("reply") or "")[:1200]
            created_list = list(sub_res.get("created_files") or [])
            board.update_task_status(
                tid,
                status="completed" if ok else "failed",
                result_summary=reply_txt,
                created_files=created_list,
            )
            return {
                "task_id": tid,
                "task_index": idx + 1,
                "depends_on": deps,
                "prompt": sub_prompt[:140],
                "status": sub_res.get("status"),
                "reply": reply_txt,
                "steps_used": len(sub_res.get("steps") or []),
                "created_files": created_list,
            }

        results = []
        wt_conflicts: List[Any] = []
        wt_auto_merged: List[Any] = []
        exec_mode = "sequential_vram_safe"

        if (not has_dag_deps) and use_parallel and len(task_specs) > 1 and git_repo_root is not None:
            import tempfile
            import shutil
            from concurrent.futures import ThreadPoolExecutor

            ws_resolved = Path(ws_dir).resolve()
            try:
                rel_ws = ws_resolved.relative_to(git_repo_root)
            except ValueError:
                rel_ws = Path(".")

            tmp_base = Path(tempfile.mkdtemp(prefix="unleash_wt_"))
            wt_entries: List[Tuple[int, Path, Path]] = []
            repo_root_str = str(git_repo_root)
            try:
                for idx in range(len(task_specs)):
                    wt_path = tmp_base / f"worker_{idx + 1}"
                    add_proc = subprocess.run(
                        ["git", "-C", repo_root_str, "worktree", "add", "--detach", str(wt_path), "HEAD"],
                        capture_output=True, text=True, timeout=15.0,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    )
                    if add_proc.returncode == 0:
                        wt_entries.append((idx, wt_path, (wt_path / rel_ws)))

                if len(wt_entries) == len(task_specs):
                    def _exec_wt(entry):
                        w_idx, w_root, w_ws = entry
                        out = _exec_sub((w_idx, task_specs[w_idx]), override_ws=str(w_ws))
                        st_proc = subprocess.run(
                            ["git", "-C", str(w_root), "status", "--porcelain", "-uall"],
                            capture_output=True, text=True, timeout=5.0,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                        )
                        changed, deleted = _parse_worktree_porcelain(st_proc.stdout if st_proc.returncode == 0 else "")
                        out["_wt_root"] = w_root
                        out["changed_files"] = changed
                        out["deleted_files"] = deleted
                        return out

                    with ThreadPoolExecutor(max_workers=min(4, len(wt_entries))) as pool:
                        wt_results = list(pool.map(_exec_wt, wt_entries))

                    results, wt_conflicts, wt_auto_merged = merge_worktree_results(git_repo_root, wt_results)
                    exec_mode = "parallel_worktree_with_conflicts" if wt_conflicts else "parallel_worktree"
                else:
                    git_repo_root = None
            finally:
                for _, w_root, _ in wt_entries:
                    try:
                        subprocess.run(
                            ["git", "-C", repo_root_str, "worktree", "remove", "--force", str(w_root)],
                            capture_output=True, text=True, timeout=10.0,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                        )
                    except Exception:
                        pass
                shutil.rmtree(tmp_base, ignore_errors=True)

        if not results:
            idx_by_id = {spec["id"]: idx for idx, spec in enumerate(task_specs)}
            if has_dag_deps:
                from concurrent.futures import ThreadPoolExecutor

                wave_count = 0
                while True:
                    ready = board.ready_tasks(only_ids=batch_ids)
                    if not ready:
                        break
                    wave_count += 1
                    wave_pairs = [(idx_by_id[bt.task_id], task_specs[idx_by_id[bt.task_id]]) for bt in ready]
                    if use_parallel and len(wave_pairs) > 1:
                        with ThreadPoolExecutor(max_workers=min(4, len(wave_pairs))) as pool:
                            results.extend(list(pool.map(_exec_sub, wave_pairs)))
                    else:
                        for pair in wave_pairs:
                            results.append(_exec_sub(pair))
                exec_mode = "dag_parallel_waves" if use_parallel else "dag_sequential_waves"
            elif use_parallel and len(task_specs) > 1:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=min(4, len(task_specs))) as pool:
                    results = list(pool.map(_exec_sub, enumerate(task_specs)))
                exec_mode = "parallel"
            else:
                for pair in enumerate(task_specs):
                    results.append(_exec_sub(pair))
                exec_mode = "sequential_vram_safe"

        sub_out: Dict[str, Any] = {
            "status": "success",
            "execution_mode": exec_mode,
            "hardware_parallel_capable": can_parallel,
            "vram_free_gb": tier.get("vram_free_gb"),
            "results": results,
            "board_snapshot": board.snapshot(),
        }
        if wt_auto_merged:
            sub_out["auto_merged_files"] = wt_auto_merged
        if wt_conflicts:
            sub_out["conflicts"] = wt_conflicts
        return sub_out

    else:
        # Check dynamic MCP (Model Context Protocol) tools
        try:
            from backend.core.mcp_client import get_mcp_manager
            mgr = get_mcp_manager()
            if mgr.is_mcp_tool(tool_name) or "__" in tool_name:
                return mgr.dispatch_tool(tool_name, args, context)
        except Exception as e:
            pass
        return {"status": "error", "error": f"Unknown tool '{tool_name}'. Available: {[t['name'] for t in get_all_tool_schemas()]}"}


LEAN_TOOLS_SCHEMA = [
    {
        "name": "write_project_file",
        "description": "Create or overwrite a file at any arbitrary nested path in the project workspace (e.g. main.py, src/api/auth.py, database/schema.sql, index.html).",
        "parameters": {
            "file_path": "Relative path to file (e.g. 'main.py', 'src/app.js', 'index.html')",
            "content": "Full content of the file to write"
        }
    },
    {
        "name": "delete_project_file",
        "description": "Delete a file from the project workspace. Triggers a Human-in-the-Loop confirmation gate and saves an automatic time-machine rollback snapshot before unlinking.",
        "parameters": {
            "file_path": "Relative path to file in project workspace to delete"
        }
    },
    {
        "name": "edit_project_file",
        "description": "Surgically edit an existing file by replacing an exact code snippet or function block.",
        "parameters": {
            "file_path": "Relative path to file (e.g. 'main.py', 'src/app.js')",
            "target": "Exact existing code string to be replaced (must match whitespace exactly)",
            "replacement": "New code string to replace the target with"
        }
    },
    {
        "name": "read_project_file",
        "description": "Read the text content of a file in the project workspace.",
        "parameters": {
            "file_path": "Relative path to file (e.g. 'main.py', 'src/app.js')"
        }
    }
]


FRONTIER_TOOLS_SCHEMA = [
    {
        "name": "update_plan",
        "description": "Create or update your live step-by-step execution checklist shown to the user. Always call this before starting multi-step tasks and update statuses as you complete each step.",
        "parameters": {
            "steps": "Array of objects: [{\"title\": \"Short step description\", \"status\": \"in_progress|pending|done|failed\"}]"
        }
    },
    {
        "name": "list_dir",
        "description": "List files and subdirectories in a folder (relative to workspace or any safe Windows path like C:\\coding\\my_app or ~\\Desktop).",
        "parameters": {
            "dir_path": "Directory path to list (default '.')"
        }
    },
    {
        "name": "read_file",
        "description": "Read numbered lines from a file (relative to workspace or safe Windows path). Use start_line and end_line to read large files economically.",
        "parameters": {
            "file_path": "File path to read",
            "start_line": "Optional 1-indexed start line",
            "end_line": "Optional 1-indexed end line"
        }
    },
    {
        "name": "edit_file",
        "description": "Surgically replace an exact existing block of text/code in a file. Always read_file first so 'target' matches existing lines accurately.",
        "parameters": {
            "file_path": "File path to modify",
            "target": "Exact existing lines to replace",
            "replacement": "New replacement lines"
        }
    },
    {
        "name": "write_file",
        "description": "Create a new file or completely overwrite an existing file at a relative or safe absolute OS path.",
        "parameters": {
            "file_path": "File path to write",
            "content": "Full file content"
        }
    },
    {
        "name": "search_files",
        "description": "Search for a keyword or regex pattern across files in a directory.",
        "parameters": {
            "query": "Text or regex pattern to search for",
            "dir_path": "Optional directory path (default '.')"
        }
    },
    {
        "name": "manage_subagent",
        "description": "Spawn, inspect, list, or kill async helper subagents governed by the 2-axis Model x Hardware policy (blocked on compact tier; sequential relay on edge GPU; parallel on Cloud/pro GPU; max depth 1).",
        "parameters": {
            "action": "'spawn', 'status', 'list', or 'kill'",
            "role": "Short role name for action='spawn' (e.g. 'Codebase Researcher', 'Test Verifier')",
            "prompt": "Clear task prompt for action='spawn'",
            "subagent_id": "Subagent ID for 'status' or 'kill'"
        }
    },
    {
        "name": "generate_image",
        "description": "Generate or edit an image using the user's configured image engine (local ComfyUI/A1111 or cloud Gemini/OpenAI). Pass reference_images only when editing or remixing an existing image.",
        "parameters": {
            "prompt": "Detailed visual description of the image to generate or edit",
            "aspect_ratio": "Optional: '1:1', '16:9', '9:16', '4:3', or '3:4' (default '1:1')",
            "reference_images": "Optional list of existing image paths/filenames to edit or remix (leave empty for fresh images)"
        }
    },
    {
        "name": "list_connected_accounts",
        "description": "List connected external accounts (APIs, IMAP/SMTP email, MCP servers, browser sessions) with masked status (never exposes secrets).",
        "parameters": {}
    },
    {
        "name": "watch_account",
        "description": "Manage battery-friendly on-demand watchers for connected accounts (idle by default until requested). Actions: list, add, check_now, pause, resume, delete.",
        "parameters": {
            "action": "'list', 'add', 'check_now', 'pause', 'resume', or 'delete'",
            "account_id": "Connected account ID (for 'add')",
            "label": "Short watcher label (for 'add')",
            "watch_id": "Watcher ID (for 'check_now', 'pause', 'resume', 'delete')",
            "endpoint_or_folder": "Optional REST path or IMAP folder (default 'INBOX')",
            "contains": "Optional case-insensitive match text",
            "sender_filter": "Optional sender/origin substring",
            "interval_sec": "Optional interval in seconds (min 60, default 900)",
            "one_shot": "Optional bool: auto-stop after first match (default true)"
        }
    },
    {
        "name": "queue_account_action",
        "description": "Queue a mutating REST API request under human approval (never executes until user clicks Approve).",
        "parameters": {
            "account_id": "Connected api_token account ID",
            "summary": "Plain-language summary of what the action will do",
            "method": "'POST', 'PUT', 'PATCH', or 'DELETE' (default 'POST')",
            "path": "Relative API path",
            "payload": "Optional JSON request body object"
        }
    },
    {
        "name": "manage_background_task",
        "description": "Start, inspect, list, send input to, or kill non-blocking background shell jobs (long builds, tests, dev servers) without blocking the turn.",
        "parameters": {
            "action": "'start', 'status', 'list', 'send_input', or 'kill'",
            "command": "Shell command to run (required for action='start')",
            "cwd": "Optional working directory for action='start'",
            "job_id": "Background job ID (required for 'status', 'send_input', 'kill')",
            "input": "Text to send to stdin (for action='send_input')",
            "tail_lines": "Optional output tail line count (default 40)"
        }
    },
    {
        "name": "run_command",
        "description": "Run a shell/terminal command in a persistent stateful project PTY session (preserves cd, env vars, and venvs across calls; enforces sandbox jail) and observe stdout, stderr, cwd, and exit_code.",
        "parameters": {
            "command": "Command string to execute",
            "cwd": "Optional working directory override",
            "timeout": "Optional timeout in seconds (default 30)",
            "session_id": "Optional persistent PTY session ID (default 'default')",
            "background": "Optional boolean (true to start non-blocking interactive/background PTY)"
        }
    },
    {
        "name": "get_workstation_telemetry",
        "description": "Inspect real-time physical RAM, GPU thermals/load, battery, active window, and top processes.",
        "parameters": {}
    },
    {
        "name": "launch_application",
        "description": "Launch a desktop application discovered dynamically on Windows/macOS/Linux (e.g. vscode, chrome, notepad, terminal).",
        "parameters": {
            "app_name": "Application name to open"
        }
    },
    {
        "name": "browser_navigate",
        "description": "Open or navigate the stateful visible browser to any URL (preserves logins across turns) and inspect its visible interactive elements (inputs, buttons, links).",
        "parameters": {
            "url": "URL to open (e.g. 'https://github.com', 'https://youtube.com')"
        }
    },
    {
        "name": "browser_type",
        "description": "Type text into an input or search box in the open browser (optionally pressing Enter).",
        "parameters": {
            "selector": "CSS selector from interactive_elements (e.g. 'input[name=\"q\"]')",
            "text": "Text to type",
            "press_enter": "Optional boolean (true to submit with Enter)"
        }
    },
    {
        "name": "browser_click",
        "description": "Click a button, link, or item in the open browser by CSS selector or visible text.",
        "parameters": {
            "selector": "CSS selector or empty string if clicking by text",
            "text": "Optional visible text to click"
        }
    },
    {
        "name": "browser_extract",
        "description": "Read the visible text content and top links from the currently open browser page.",
        "parameters": {}
    },
    {
        "name": "analyze_screen_vision",
        "description": "Capture the live desktop screen and inspect visible windows, UI text, errors, or active browser/editor content.",
        "parameters": {
            "prompt": "Optional specific question about what is on the screen"
        }
    }
]


FRONTIER_PRO_EXTRA_TOOLS = [
    {
        "name": "search_web_docs",
        "description": "Search privacy-preserving web documentation for library APIs, error fixes, or modern frameworks.",
        "parameters": {
            "query": "Documentation or error query to search"
        }
    },
    {
        "name": "remember_preference",
        "description": "Persist an architectural decision, user preference, or key project fact across sessions.",
        "parameters": {
            "category": "'profile', 'guideline', 'rule', or 'fact'",
            "key": "Short identifier key",
            "value": "Fact or rule to remember"
        }
    },
    {
        "name": "recall_memory",
        "description": "Recall previously saved facts, preferences, project notes, or full date-filtered session transcripts from persistent memory.",
        "parameters": {
            "query": "Topic, keyword, or date phrase to recall",
            "days_ago": "Optional integer days ago (e.g. 2)",
            "include_details": "Optional boolean for full verbatim transcript details"
        }
    },
    {
        "name": "delete_project_file",
        "description": "Safely delete an obsolete file (auto-creates a rollback snapshot first).",
        "parameters": {
            "file_path": "File path to delete"
        }
    },
    {
        "name": "list_ui_elements",
        "description": "Inspect real interactive UI controls (buttons, inputs, menu items) and their exact (x, y) coordinates in an open native Windows app via UI Automation.",
        "parameters": {
            "window_title": "Optional partial window title (defaults to focused window)"
        }
    },
    {
        "name": "read_document",
        "description": "Read PDF, CSV, Excel (.xlsx/.xls), Word (.docx), PowerPoint (.pptx), image (OCR), or plain-text documents cleanly.",
        "parameters": {
            "file_path": "Path to the document file",
            "start_page": "Optional 1-indexed start page for PDFs (default 1)",
            "end_page": "Optional 1-indexed end page for PDFs"
        }
    },
    {
        "name": "find_files",
        "description": "Recursively locate files matching a glob pattern (e.g. '*.pdf', '*growth*') across permitted folders.",
        "parameters": {
            "dir_path": "Directory path to search",
            "name_pattern": "Filename glob pattern (e.g. '*.pdf')"
        }
    },
    {
        "name": "read_emails",
        "description": "Read recent or unread inbox emails via IMAP4_SSL.",
        "parameters": {
            "unread_only": "True for unread messages (default True)",
            "query": "Optional search filter",
            "limit": "Max messages to inspect (default 10)"
        }
    },
    {
        "name": "send_email",
        "description": "Send an email with optional attachments via SMTP. Returns dry-run preview when confirm=False.",
        "parameters": {
            "to": "Recipient email(s)",
            "subject": "Email subject",
            "body": "Plain-text body",
            "attachments": "Optional list of file paths",
            "confirm": "Set False first for preview; True after approval"
        }
    },
    {
        "name": "gui_computer_use",
        "description": "Self-healing desktop GUI control: UIA tree first, vision fallback, before/after state verification & popup detection, plus procedural habit caching. Use paste_code / replace_code (clipboard Ctrl+V) instead of raw type for multi-line code editors.",
        "parameters": {
            "action": "move | click | double_click | right_click | click_target | double_click_target | type_target | type | paste | paste_target | paste_code | replace_code | press | scroll",
            "target": "Optional UI element description for click_target/type_target/paste_code",
            "x": "Optional screen X coordinate",
            "y": "Optional screen Y coordinate",
            "text": "Optional text/code to type or paste cleanly",
            "key": "Optional key/hotkey to press",
            "window_title": "Optional window filter",
            "press_enter": "Optional boolean to press Enter",
            "clear_existing": "Optional boolean to Ctrl+A before pasting",
            "amount": "Optional scroll amount"
        }
    },
    {
        "name": "read_scrollable_screen",
        "description": "Extract text/code from the active screen or window. In 'auto' mode tries lossless clipboard Ctrl+A/C extraction first (preserving prior clipboard), falling back to multi-scroll VLM capture if needed.",
        "parameters": {
            "prompt": "Optional extraction question (defaults to verbatim problem, constraints, examples, starter code)",
            "max_scrolls": "Optional integer scroll count 0..6 (default 3)",
            "scroll_amount": "Optional scroll wheel units per step (default 5)",
            "window_title": "Optional window title to focus first",
            "direction": "Optional 'down' (default) or 'up'",
            "extract_mode": "Optional 'auto' (default: clipboard-first then VLM), 'clipboard', or 'vision'"
        }
    },
    {
        "name": "capture_camera_photo",
        "description": "Capture a photo from the local webcam and save it to disk.",
        "parameters": {
            "filename": "Optional output filename",
            "camera_index": "Optional camera index (defaults to UNLEASH_CAMERA_INDEX or 0)"
        }
    },
    {
        "name": "schedule_resume",
        "description": "Schedule a persistent non-blocking timer that pauses the turn safely and automatically resumes the agent when elapsed.",
        "parameters": {
            "seconds": "Delay in seconds before resuming",
            "prompt": "Instruction or check to perform on wakeup",
            "park_turn": "Optional boolean (default true to park turn cleanly)"
        }
    },
    {
        "name": "run_background_command",
        "description": "Run a long terminal/build command asynchronously in the background (persisted in SQLite), optionally auto-resuming the agent when done.",
        "parameters": {
            "command": "Shell command to run in background",
            "cwd": "Optional working directory",
            "park_turn": "Optional boolean (true to wait async; false to keep polling with check_async_jobs)"
        }
    },
    {
        "name": "check_async_jobs",
        "description": "Inspect running or completed background commands and scheduled resume timers.",
        "parameters": {
            "job_id": "Optional specific job_id to inspect"
        }
    },
    {
        "name": "run_subagent_tasks",
        "description": "Delegate sub-tasks (flat or dependency-ordered DAG objects with id/task/depends_on) to scoped subagents backed by the shared SubagentBoard. Runs parallel waves on Cloud / >=12GB VRAM, and sequentially on smaller GPUs.",
        "parameters": {
            "tasks": "Array of task strings OR objects {id, task, depends_on} (max 6)",
            "max_steps": "Optional max steps per subagent (default 8)"
        }
    },
    {
        "name": "board_publish_artifact",
        "description": "Publish a named shared artifact or note onto the project SubagentBoard for downstream workers.",
        "parameters": {
            "name": "Artifact key (e.g. 'api_contract')",
            "content": "Artifact payload text/JSON",
            "artifact_type": "Optional 'text' | 'json' | 'code'"
        }
    },
    {
        "name": "board_read_board",
        "description": "Inspect the project SubagentBoard tasks, dependencies, published artifacts, and notes.",
        "parameters": {
            "artifact_name": "Optional artifact key to read"
        }
    },
    {
        "name": "find_symbol_references",
        "description": "Find all definitions, imports, and cross-file references to a symbol across nested subdirectories.",
        "parameters": {
            "symbol": "Exact function, class, or variable name to locate",
            "dir_path": "Optional subdirectory filter (default '.')"
        }
    },
    {
        "name": "get_repo_map",
        "description": "Return an import-centrality ranked AST signature and dependency map of the repository.",
        "parameters": {
            "max_chars": "Optional character budget (default 2500)"
        }
    },
    {
        "name": "semantic_code_search",
        "description": "Search the codebase semantically across AST-chunked functions, classes, and methods.",
        "parameters": {
            "query": "Natural language question or concept/identifier query",
            "top_k": "Optional integer max results (default 8)",
            "language": "Optional language filter",
            "path_prefix": "Optional relative path prefix filter"
        }
    },
    {
        "name": "lsp_query",
        "description": "Query persistent LSP server for go-to-definition, find-references, or hover type info.",
        "parameters": {
            "path": "Relative file path in the project",
            "action": "LSP action: 'definition', 'references', or 'hover'",
            "line": "1-based line number (default 1)",
            "col": "1-based column number (default 1)"
        }
    },
    {
        "name": "pty_send_input",
        "description": "Send stdin input to a running interactive/background PTY session and return new output.",
        "parameters": {
            "session_id": "Active PTY session ID",
            "text": "Text/line to write to stdin",
            "append_newline": "Optional boolean (default true)",
            "wait_ms": "Optional integer wait milliseconds (default 250)"
        }
    },
    {
        "name": "pty_read_output",
        "description": "Read non-blocking stdout/stderr output from an interactive or background PTY session.",
        "parameters": {
            "session_id": "PTY session ID to inspect",
            "since_offset": "Optional integer character offset for incremental polling",
            "tail_lines": "Optional integer trailing lines (default 120)"
        }
    },
    {
        "name": "pty_kill",
        "description": "Terminate a PTY session and its child process tree.",
        "parameters": {
            "session_id": "PTY session ID to terminate"
        }
    }
]


_FRONTIER_OS_PILOT_EXTRAS = (
    "system_control",
    "list_open_windows",
    "focus_window",
    "inspect_desktop_ui",
    "gui_computer_use",
    "desktop_type",
    "desktop_hotkey",
    "media_edit",
    "inspect_webcam",
    "render_dashboard",
    "get_current_time",
    "send_desktop_notification",
    "prepare_desktop_message",
    "speak_aloud",
    "set_voice_mode",
    "get_voice_mode",
    "configure_wake_word",
    "browser_scroll",
    "browser_screenshot",
    "browser_close",
    "browser_search_and_read",
    "forget_memory",
    "consolidate_memory",
    "configure_email_credentials",
)


def get_tool_schemas(mode: str = "full") -> List[Dict[str, Any]]:
    """Returns tool schemas according to compute tier: frontier (14 tools), frontier_pro (coding + OS Pilot + MCP), lean (4 tools), or full."""
    if mode == "frontier":
        return list(FRONTIER_TOOLS_SCHEMA)
    if mode == "frontier_pro":
        base = list(FRONTIER_TOOLS_SCHEMA) + list(FRONTIER_PRO_EXTRA_TOOLS)
        seen = {t["name"] for t in base}
        extra_map = {t["name"]: t for t in AGENT_TOOLS_SCHEMA if t.get("name") in _FRONTIER_OS_PILOT_EXTRAS}
        for name in _FRONTIER_OS_PILOT_EXTRAS:
            if name not in seen and name in extra_map:
                base.append(extra_map[name])
                seen.add(name)
        try:
            from backend.core.mcp_client import get_mcp_manager
            for m_tool in get_mcp_manager().get_all_tool_schemas():
                if m_tool.get("name") and m_tool["name"] not in seen:
                    base.append(m_tool)
                    seen.add(m_tool["name"])
        except Exception:
            pass
        return base
    if mode == "lean":
        return list(LEAN_TOOLS_SCHEMA)
    return get_all_tool_schemas()


_INT_PARAM_NAMES = {
    "start_line", "end_line", "max_scrolls", "scroll_amount", "seconds",
    "x", "y", "camera_index", "start_page", "end_page", "limit",
    "days_ago", "max_steps", "amount", "timeout", "since_offset", "tail_lines", "wait_ms",
    "top_k", "line", "col",
}
_BOOL_PARAM_NAMES = {
    "press_enter", "clear_existing", "park_turn", "confirm",
    "unread_only", "include_details", "parallel", "background", "append_newline",
    "use_embeddings",
}


def convert_schemas_to_openai_tools(schemas: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Converts any list of Unleash-Agent or MCP tool schemas into standard OpenAI/Ollama
    JSON-Schema function definitions (`{"type": "function", "function": ...}`).
    """
    definitions: List[Dict[str, Any]] = []
    for t in schemas:
        name = str(t.get("name") or "").strip()
        if not name:
            continue
        desc = str(t.get("description") or "").strip()
        raw_params = t.get("parameters") or {}

        # Pass through if already strict JSON Schema object (e.g. MCP servers)
        if isinstance(raw_params, dict) and raw_params.get("type") == "object" and "properties" in raw_params:
            json_schema = raw_params
        else:
            properties: Dict[str, Any] = {}
            required: List[str] = []
            for p_name, p_val in (raw_params.items() if isinstance(raw_params, dict) else []):
                p_desc = str(p_val or "").strip()
                p_low = p_desc.lower()
                if p_name == "steps":
                    prop = {
                        "type": "array",
                        "description": p_desc,
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "status": {"type": "string", "enum": ["pending", "in_progress", "done", "failed", "skipped"]},
                            },
                            "required": ["title", "status"],
                        },
                    }
                elif p_name in ("tasks", "attachments") or p_low.startswith("array of"):
                    prop = {"type": "array", "items": {"type": "string"}, "description": p_desc}
                elif p_name in _INT_PARAM_NAMES or "integer" in p_low:
                    prop = {"type": "integer", "description": p_desc}
                elif p_name in _BOOL_PARAM_NAMES or "boolean" in p_low or p_low.startswith("true for"):
                    prop = {"type": "boolean", "description": p_desc}
                else:
                    prop = {"type": "string", "description": p_desc}

                properties[p_name] = prop
                if not (
                    p_low.startswith("optional")
                    or "default " in p_low
                    or "(default" in p_low
                    or p_low.startswith("set false")
                ):
                    required.append(p_name)

            json_schema = {
                "type": "object",
                "properties": properties,
            }
            if required:
                json_schema["required"] = required

        definitions.append({
            "type": "function",
            "function": {
                "name": name,
                "description": desc,
                "parameters": json_schema,
            },
        })
    return definitions


def get_openai_tool_definitions(mode: str = "frontier_pro") -> List[Dict[str, Any]]:
    """Returns OpenAI/Ollama JSON-Schema function definitions for the selected schema mode."""
    return convert_schemas_to_openai_tools(get_tool_schemas(mode=mode))


def get_all_tool_schemas() -> List[Dict[str, Any]]:
    """Returns combined list of native agent tools and dynamically discovered MCP server tools."""
    schemas = list(AGENT_TOOLS_SCHEMA)
    try:
        from backend.core.mcp_client import get_mcp_manager
        mcp_tools = get_mcp_manager().get_all_tool_schemas()
        schemas.extend(mcp_tools)
    except Exception:
        pass
    return schemas


def format_tools_for_modelfile_system() -> str:
    """
    Dynamically generates the tool declaration block for Ollama Modelfiles.
    Zero hardcoding: introspects active tool schemas and builds standard ReAct invocation grammar.
    """
    tools = get_all_tool_schemas()
    lines = [
        "### AVAILABLE TOOLS & ACTIONS:",
        "You have direct executive control over the host operating system via tool calling.",
        "To invoke an action, format your reasoning and action as follows:",
        "Thought: <your reason for choosing this action>",
        "Action: <tool_name>(<json_arguments>)",
        "",
        "Supported Tools:"
    ]
    for t in tools:
        param_desc = ", ".join([f'"{k}": <{v}>' for k, v in t.get("parameters", {}).items()])
        lines.append(f"- {t['name']}({{{param_desc}}}): {t.get('description', '')}")
    return "\n".join(lines)
