#!/usr/bin/env python3
"""
OCR Table Extraction to CSV/Excel
Version 6.0

Extracts "Sub-Account Postings" rows from green-on-black terminal screenshots.

Pipeline per image:
  1. Crop to the terminal area (drops title bar, menu, Windows taskbar).
  2. Measure the on-screen text height and rescale so the text is always the
     same size for Tesseract. This is what keeps results stable when the
     terminal font / window size changes.
  3. One Tesseract pass (image_to_data) -> text lines + word boxes.
  4. Parse each line by column structure (date, trans no, G/L, document,
     original amount, accounting amount). Date/amount parsing tolerates common
     OCR confusions (e.g. '/' read as '7', 'O' read as '0').
  5. Any row that fails validation is re-read from just that line with
     alternative preprocessing, and the best-validated reading is kept.

Images are processed in parallel. The masked preview reuses the boxes from
step 3, so it no longer costs a second OCR pass.
"""
import csv
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Iterable, Optional

# Each tesseract process should use a single thread; parallelism comes from
# running several images at once (much faster on multi-core laptops).
os.environ.setdefault('OMP_THREAD_LIMIT', '1')

import builtins

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass


def print(*args, **kwargs):
    """Print wrapper: ASCII fallback on encoding errors, always flushed so the
    GUI can stream progress live."""
    kwargs.setdefault('flush', True)
    try:
        builtins.print(*args, **kwargs)
    except UnicodeEncodeError:
        safe_args = [str(arg).encode('ascii', 'replace').decode('ascii') for arg in args]
        builtins.print(*safe_args, **kwargs)


# ============================================================================
# SETTINGS
# ============================================================================

try:
    from settings import ocr, preprocessing, paths, error_correction, output, logging, batch
    SETTINGS_LOADED = True
except ImportError:
    print("Warning: settings.py not found, using default settings")
    SETTINGS_LOADED = False

    class _Empty:
        pass

    ocr = preprocessing = paths = error_correction = output = logging = batch = _Empty()


def _cfg(section, name, default):
    return getattr(section, name, default)


DEFAULT_COLUMNS = [
    'source_image', 'cr_table', 'row_no', 'transaction_date',
    'pfx_document_number', 'original_amount', 'accounting_amount', 'raw_ocr_line',
]
CONSOLE_WIDTH = _cfg(logging, 'CONSOLE_WIDTH', 70)

# ============================================================================
# REGEX PATTERNS
# ============================================================================

YEAR_RE = re.compile(r"^(19|20)\d{2}$")
# The code may be glued to neighbouring words ('c/R Table7AACPruBSN'): stop it
# where the next capitalised word starts.
CR_RE = re.compile(r"[Cc]\s*/\s*R\s*Tab[l1I]e\s*[^\w]*([A-Za-z0-9?]{3,8}?)(?=[A-Z][a-z]|\s|$)")
DOC_RE = re.compile(r"\b[A-Z]\d{3}\b")
SECTION_RE = re.compile(r"^(section_\d+)_page_\d+", re.IGNORECASE)

# Date token after fixing digit look-alikes. Separators may be read as
# '/', '7', '1' or dropped entirely ('01709/2025', '0109/2025').
DATE_TOKEN_RE = re.compile(r"^[^\dA-Za-z]*(\d{2})([/71|]?)(\d{2})([/71|]?)(\d{4})[^\d]*$")
# a charge always shows 2 decimals (".30-", "1.17-"); a reversal row may be cut
# short by the screen ("2.0 +"), so '+' allows 1-2 decimals
AMOUNT_OK_RE = re.compile(r"^\d*\.(\d{2}-|\d{1,2}\+)$")
DOC_OK_RE = re.compile(r"^[A-Z0-9]{4}$")

# Letters Tesseract commonly returns instead of digits inside numeric fields
DIGIT_FIX = str.maketrans({
    'O': '0', 'o': '0', 'D': '0', 'Q': '0', 'U': '0',
    'I': '1', 'l': '1', 'i': '1', '|': '1', '!': '1', ']': '1', '[': '1',
    'S': '5', 's': '5', 'Z': '2', 'z': '2', 'B': '8', 'g': '9', 'q': '9', '?': '7',
})

TRANS = str.maketrans(_cfg(error_correction, 'AMOUNT_CHAR_TRANSLATION', {
    ',': '.', '=': '-', '—': '-', '–': '-',
    'I': '1', 'l': '1', 'i': '1', '|': '1',
    'O': '0', 'o': '0',
    'T': '7', 't': '7',
}))

SUPPORTED_IMAGE_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.bmp', '.tif', '.tiff', '.webp'}


# ============================================================================
# TESSERACT SETUP
# ============================================================================

_TESSERACT_READY = False


def configure_tesseract():
    """Point pytesseract at tesseract.exe (settings path, PATH, or common
    Windows install folders)."""
    global _TESSERACT_READY
    if _TESSERACT_READY:
        return
    import pytesseract

    candidates = []
    configured = _cfg(ocr, 'TESSERACT_PATH', '')
    if configured:
        candidates.append(configured)
    if not shutil.which('tesseract'):
        candidates += [
            r'C:\Program Files\Tesseract-OCR\tesseract.exe',
            r'C:\Program Files (x86)\Tesseract-OCR\tesseract.exe',
            os.path.expandvars(r'%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe'),
            os.path.expandvars(r'%LOCALAPPDATA%\Tesseract-OCR\tesseract.exe'),
        ]
    for cand in candidates:
        if cand and os.path.isdir(cand):
            cand = os.path.join(cand, 'tesseract.exe')
        if cand and os.path.isfile(cand):
            pytesseract.pytesseract.tesseract_cmd = cand
            break
    _TESSERACT_READY = True


def _tesseract_config(psm=None):
    psm = psm or _cfg(ocr, 'PSM_MODE', '6')
    oem = _cfg(ocr, 'OCR_ENGINE_MODE', 3)
    # preserve_interword_spaces keeps column gaps; dpi silences the
    # "invalid resolution" warning and keeps scaling consistent
    return f"--oem {oem} --psm {psm} -c preserve_interword_spaces=1 --dpi 300"


# ============================================================================
# IMAGE PREPROCESSING
# ============================================================================

def load_image(path):
    """Load an image as BGR (works with non-ASCII Windows paths)."""
    import cv2
    import numpy as np
    data = np.fromfile(str(path), dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
    if img is None:
        raise FileNotFoundError(f"Could not load image: {path}")
    return img


def _longest_run(mask, max_gap=0):
    """Longest run of True values; gaps of up to max_gap False values are
    bridged (the emulator's crosshair cursor draws thin lines across the
    terminal that must not split it)."""
    mask = list(mask)
    if max_gap:
        n, i = len(mask), 0
        while i < n:
            if not mask[i]:
                j = i
                while j < n and not mask[j]:
                    j += 1
                if 0 < i and j < n and j - i <= max_gap:
                    mask[i:j] = [True] * (j - i)
                i = j
            else:
                i += 1
    best_start, best_end, start = 0, 0, None
    for i, flag in enumerate(mask + [False]):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            if i - start > best_end - best_start:
                best_start, best_end = start, i
            start = None
    return best_start, best_end


def find_terminal_region(img):
    """Return (x0, y0, x1, y1) of the dark terminal area, or the full image."""
    h, w = img.shape[:2]
    if not _cfg(preprocessing, 'AUTO_CROP_TERMINAL', True):
        return 0, 0, w, h
    dark = img.max(axis=2) < 45
    gap = max(4, min(h, w) // 150)
    y0, y1 = _longest_run(dark.mean(axis=1) > 0.55, gap)
    if y1 - y0 < h * 0.3:
        return 0, 0, w, h
    x0, x1 = _longest_run(dark[y0:y1].mean(axis=0) > 0.55, gap)
    if x1 - x0 < w * 0.3:
        x0, x1 = 0, w
    return x0, y0, x1, y1


def estimate_text_height(gray):
    """Median height (px) of text lines in a light-on-dark grayscale image."""
    import numpy as np
    rows_with_text = (gray > 100).sum(axis=1) > 2
    runs, start = [], None
    for i, flag in enumerate(list(rows_with_text) + [False]):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            runs.append(i - start)
            start = None
    runs = [r for r in runs if r >= 4]
    return float(np.median(runs)) if runs else None


class Prepared:
    """A preprocessed image plus the mapping back to source coordinates."""

    def __init__(self, image, scale, offset, border):
        self.image = image
        self.scale = scale
        self.offset = offset
        self.border = border

    def to_source(self, left, top, width, height):
        s = self.scale
        x = (left - self.border) / s + self.offset[0]
        y = (top - self.border) / s + self.offset[1]
        return int(x), int(y), int(width / s), int(height / s)


def compute_scale(text_height):
    if current_engine() == 'rapidocr':
        target = float(_cfg(ocr, 'RAPIDOCR_TEXT_HEIGHT', 16))
    else:
        target = float(_cfg(ocr, 'TARGET_TEXT_HEIGHT', 30))
    max_up = float(_cfg(ocr, 'MAX_UPSCALE', 4.0))
    min_scale = float(_cfg(ocr, 'MIN_SCALE', 0.6))
    if not text_height:
        return 1.0
    return max(min_scale, min(max_up, target / text_height))


def remove_rule_lines(crop):
    """Blank out long thin straight lines: the emulator's crosshair cursor
    (one vertical + one horizontal line through the whole terminal) and the
    screen's separator rules. A line through '4181010000' or between '2.02'
    and '-' otherwise breaks the row. Characters are never that long."""
    import numpy as np
    if not _cfg(preprocessing, 'REMOVE_CROSSHAIR', True) or crop.size == 0:
        return crop
    bright = crop.max(axis=2) > 80
    h, w = bright.shape
    cols = np.where(bright.mean(axis=0) > 0.45)[0]
    rows = np.where(bright.mean(axis=1) > 0.6)[0]
    # a rule is 1-3 px thick; a wider bright band is not a line (e.g. a dialog)
    def thin(idx):
        out, run = [], []
        for i in list(idx) + [None]:
            if run and (i is None or i != run[-1] + 1):
                if len(run) <= 3:
                    out.extend(run)
                run = []
            if i is not None:
                run.append(i)
        return out
    cols, rows = thin(cols), thin(rows)
    if not cols and not rows:
        return crop
    # clear a line pixel only where it is not part of a character, i.e. the
    # pixels just beside the line are dark; where it crosses a glyph stroke
    # the stroke is kept
    out = crop.copy()
    for c in cols:
        left = bright[:, max(0, c - 3)]
        right = bright[:, min(w - 1, c + 3)]
        free = ~(left | right)
        for cc in range(max(0, c - 1), min(w, c + 2)):
            out[free, cc] = 0
    for r in rows:
        up = bright[max(0, r - 3), :]
        down = bright[min(h - 1, r + 3), :]
        free = ~(up | down)
        for rr in range(max(0, r - 1), min(h, r + 2)):
            out[rr, free] = 0
    return out


def prepare(img, variant, region=None, scale=None):
    """Build an OCR-ready image.

    variant:
      'binary' - max-channel grayscale, rescaled, Otsu threshold, black on white
      'gray'   - max-channel grayscale, rescaled, inverted (no threshold)
      'color'  - original colours, rescaled
      'raw'    - original screenshot untouched (legacy behaviour)
    """
    import cv2
    if variant == 'raw':
        return Prepared(img, 1.0, (0, 0), 0)

    h, w = img.shape[:2]
    x0, y0, x1, y1 = region or (0, 0, w, h)
    crop = remove_rule_lines(img[y0:y1, x0:x1])
    gray = crop.max(axis=2)  # green / white / blue text all become bright
    if scale is None:
        scale = compute_scale(estimate_text_height(gray))
    interp = cv2.INTER_CUBIC if scale >= 1 else cv2.INTER_AREA
    border = 20

    if variant == 'color':
        out = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=interp)
        out = cv2.copyMakeBorder(out, border, border, border, border, cv2.BORDER_CONSTANT, value=(0, 0, 0))
        return Prepared(out, scale, (x0, y0), border)

    g = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=interp)
    if variant == 'binary':
        _, g = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    out = 255 - g
    out = cv2.copyMakeBorder(out, border, border, border, border, cv2.BORDER_CONSTANT, value=255)
    return Prepared(out, scale, (x0, y0), border)


# ============================================================================
# OCR
# ============================================================================

class OcrLine:
    def __init__(self, words, prepared):
        self.words = words  # list of dicts in prepared-image coordinates
        self.prepared = prepared
        self.text = ' '.join(w['text'] for w in words)
        left = min(w['left'] for w in words)
        top = min(w['top'] for w in words)
        right = max(w['left'] + w['width'] for w in words)
        bottom = max(w['top'] + w['height'] for w in words)
        self.src_box = prepared.to_source(left, top, right - left, bottom - top)


# ============================================================================
# OCR ENGINES
# ============================================================================
#   tesseract - Tesseract OCR (needs tesseract.exe installed)
#   rapidocr  - RapidOCR / PaddleOCR models on ONNX Runtime (CPU). The pip
#               package bundles its models; it is installed automatically
#               the first time it is selected.
#   template  - character template matching for the fixed terminal font
#               (templates are built from recorded sessions; see templates/)

ENGINES = ('tesseract', 'rapidocr', 'template')
RAPIDOCR_PACKAGE = 'rapidocr_onnxruntime'
TEMPLATE_DIR = Path(__file__).resolve().parent / 'templates'


class EngineUnavailable(RuntimeError):
    pass


def current_engine() -> str:
    engine = str(_cfg(ocr, 'ENGINE', 'tesseract') or 'tesseract').lower()
    return engine if engine in ENGINES else 'tesseract'


def _check_tesseract():
    try:
        import pytesseract
    except ImportError:
        _pip_install('pytesseract')
        import pytesseract
    configure_tesseract()
    try:
        pytesseract.get_tesseract_version()
    except Exception:
        raise EngineUnavailable(
            "Tesseract OCR is not installed on this computer. Install it from "
            "https://github.com/UB-Mannheim/tesseract/wiki (needs admin rights) "
            "or choose the 'rapidocr' engine.")


def _pip_install(package, log=print):
    log(f"Installing {package} (first use, downloads once)...")
    try:
        subprocess.check_call([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check', package])
    except Exception as e:
        raise EngineUnavailable(
            f"Could not install {package} automatically ({e}). Check the internet/proxy "
            f"connection, or run:  {sys.executable} -m pip install {package}")
    import importlib
    importlib.invalidate_caches()


def _check_rapidocr(log=print):
    try:
        import rapidocr_onnxruntime  # noqa: F401
    except ImportError:
        _pip_install(RAPIDOCR_PACKAGE, log)
        try:
            import rapidocr_onnxruntime  # noqa: F401
        except ImportError as e:
            raise EngineUnavailable(f"RapidOCR could not be loaded after install: {e}")


def _check_template():
    if not TEMPLATE_DIR.is_dir() or not any(TEMPLATE_DIR.glob('*.png')):
        raise EngineUnavailable(
            "Template matching has no character templates yet - they are built from a "
            "recorded session of the terminal. Use 'tesseract' or 'rapidocr' for now.")
    raise EngineUnavailable("Template matching is not implemented yet.")


def ensure_engine(engine=None, log=print, allow_fallback=True) -> str:
    """Make sure the OCR engine can run (installing its models if needed).
    Returns the engine actually used; falls back to another engine with a
    warning when the chosen one is unavailable."""
    engine = (engine or current_engine()).lower()
    if engine not in ENGINES:
        raise EngineUnavailable(f"Unknown OCR engine {engine!r}; choose one of {', '.join(ENGINES)}")
    checks = {'tesseract': _check_tesseract, 'rapidocr': lambda: _check_rapidocr(log), 'template': _check_template}
    try:
        checks[engine]()
        ocr.ENGINE = engine
        return engine
    except EngineUnavailable as e:
        if not allow_fallback:
            raise
        log(f"WARNING: OCR engine '{engine}' unavailable: {e}")
        for other in ('tesseract', 'rapidocr'):
            if other == engine:
                continue
            try:
                checks[other]()
                log(f"WARNING: falling back to OCR engine '{other}'")
                ocr.ENGINE = other
                return other
            except EngineUnavailable as e2:
                log(f"WARNING: OCR engine '{other}' unavailable: {e2}")
        raise EngineUnavailable("No OCR engine is available (see messages above).")


_rapid_local = threading.local()


def _rapid_engine():
    eng = getattr(_rapid_local, 'engine', None)
    if eng is None:
        from rapidocr_onnxruntime import RapidOCR
        threads = int(_cfg(ocr, 'RAPIDOCR_THREADS', 0) or 0)
        kwargs = {'use_cls': False}
        if threads > 0:
            kwargs['intra_op_num_threads'] = threads
        eng = RapidOCR(**kwargs)
        _rapid_local.engine = eng
    return eng


def _rapid_lines(prepared):
    """RapidOCR -> text segments grouped into lines by vertical position."""
    import numpy as np
    image = prepared.image
    if image.ndim == 2:
        image = np.dstack([image] * 3)
    result, _ = _rapid_engine()(image, use_cls=False)
    words = []
    for box, text, score in result or []:
        text = (text or '').strip()
        if not text:
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        words.append({'text': text, 'conf': float(score) * 100,
                      'left': int(min(xs)), 'top': int(min(ys)),
                      'width': int(max(xs) - min(xs)), 'height': int(max(ys) - min(ys))})
    if not words:
        return []
    heights = sorted(w['height'] for w in words)
    tol = max(3, heights[len(heights) // 2] * 0.5)
    words.sort(key=lambda w: w['top'] + w['height'] / 2)
    groups, current, cy = [], [], None
    for w in words:
        y = w['top'] + w['height'] / 2
        if current and abs(y - cy) > tol:
            groups.append(current)
            current = []
        current.append(w)
        cy = sum(x['top'] + x['height'] / 2 for x in current) / len(current)
    groups.append(current)
    lines = []
    for g in groups:
        g.sort(key=lambda w: w['left'])
        lines.append(OcrLine(g, prepared))
    lines.sort(key=lambda ln: ln.src_box[1])
    return lines


def ocr_lines(prepared, psm=None):
    """Run the selected OCR engine once; return lines top-to-bottom."""
    if current_engine() == 'rapidocr':
        return _rapid_lines(prepared)
    return _tesseract_lines(prepared, psm)


def _tesseract_lines(prepared, psm=None):
    """Run Tesseract once and return lines (with word boxes) top-to-bottom."""
    import pytesseract
    configure_tesseract()
    data = pytesseract.image_to_data(
        prepared.image, config=_tesseract_config(psm), output_type=pytesseract.Output.DICT
    )
    grouped = {}
    for i, text in enumerate(data['text']):
        text = (text or '').strip()
        try:
            conf = float(data['conf'][i])
        except (TypeError, ValueError):
            conf = -1
        if not text or conf < 0:
            continue
        key = (data['block_num'][i], data['par_num'][i], data['line_num'][i])
        grouped.setdefault(key, []).append({
            'text': text, 'conf': conf,
            'left': data['left'][i], 'top': data['top'][i],
            'width': data['width'][i], 'height': data['height'][i],
        })
    lines = []
    for words in grouped.values():
        words.sort(key=lambda w: w['left'])
        lines.append(OcrLine(words, prepared))
    lines.sort(key=lambda ln: ln.src_box[1])
    return lines


def ocr_text(path: Path) -> str:
    """Plain text of an image (kept for backward compatibility)."""
    img = load_image(path)
    prepared = prepare(img, _cfg(ocr, 'PRIMARY_VARIANT', 'binary'), find_terminal_region(img))
    return '\n'.join(line.text for line in ocr_lines(prepared))


# ============================================================================
# NORMALIZATION / PARSING
# ============================================================================

def normalize_cr_table(raw: str) -> str:
    """Normalize OCR confusion in C/R table codes.

      PIO3 -> PI03, CIO01 -> CI01, CIOQ1 -> CI01, MCO1 -> MC01, 7AAC -> 7AAC
    """
    # in this terminal font a 7 is sometimes OCRed as '?'  (VIO? -> VI07)
    s = re.sub(r'[^A-Z0-9]', '', raw.strip().upper().replace('?', '7'))
    if len(s) < 4:
        return s
    prefix, suffix = s[:2], s[2:]
    # Only codes shaped like LETTER LETTER + digits get digit repair
    if prefix.isalpha():
        mapped = suffix.replace('O', '0').replace('Q', '0').replace('I', '1').replace('L', '1')
        digits = ''.join(c for c in mapped if c.isdigit())
        if len(digits) >= 2 and sum(c.isdigit() or c in 'OQIL' for c in suffix) >= len(suffix) - 1:
            return prefix + digits[-2:]
    return s[:4]


def normalize_amount(raw: str) -> str:
    """Normalize an OCR amount token to digits, '.', '+' and '-' only."""
    s = raw.strip().replace(' ', '').replace('~', '-').translate(TRANS)
    s = re.sub(r"[^0-9A-Za-z.+-]", "", s)

    # Terminal-font 7 is often OCRed as f/F in amount columns
    s = re.sub(r"^(\d+\.\d)[fF]([+-])$", r"\g<1>7\2", s)
    s = re.sub(r"^(\d+\.\d{2})[fF]([+-])$", r"\1\2", s)

    # Known old-screen OCR substitution
    if s in {"1.47-", "1.4-", "1.41-", "1.417-"}:
        return "1.17-"

    s = re.sub(r"[^0-9.+-]", "", s)
    # A trailing sign may be doubled by OCR noise ("1.17--")
    s = re.sub(r"([+-])[+-]+$", r"\1", s)
    # Thousands separators: '1,234.56-' became '1.234.56-' -> '1234.56-'
    if s.count('.') > 1:
        head, _, tail = s.rpartition('.')
        s = head.replace('.', '') + '.' + tail
    # the decimal point was not seen: '61-' is '.61-', '187-' is '1.87-'
    if re.fullmatch(r"\d{2,}-", s):
        s = s[:-3] + '.' + s[-3:]
    return s


def parse_date_token(token: str) -> Optional[str]:
    """Return 'DD/MM/YYYY' if the token is a (possibly misread) date."""
    fixed = token.translate(DIGIT_FIX)
    m = DATE_TOKEN_RE.match(fixed)
    if not m:
        return None
    day, sep1, month, sep2, year = m.groups()
    if not (sep1 or sep2):
        return None
    d, mo, y = int(day), int(month), int(year)
    if not (1 <= d <= 31 and 1 <= mo <= 12 and 1980 <= y <= 2099):
        return None
    return f"{day}/{month}/{year}"


def _find_date(tokens):
    """Return (index_after_date, date) for the first date in the token list."""
    for i, tok in enumerate(tokens[:4]):  # the date is near the start of a row
        date = parse_date_token(tok)
        if date:
            return i + 1, date
        if i + 1 < len(tokens):  # date split in two tokens: '20/12/ 2024'
            date = parse_date_token(tok + tokens[i + 1])
            if date:
                return i + 2, date
    return None, None


def _is_amount_like(token: str) -> bool:
    return bool(re.search(r"\d[.,]|[.,]\d|\d[=+\-]$|^[.,]?\d*[=+\-]$", token))


def amount_tokens(tokens: list[str]) -> list[str]:
    """Return the last two amount tokens, joining fields split by OCR."""
    parts = [
        p for p in tokens
        if p != 'N' and (any(ch.isdigit() for ch in p) or re.search(r'[A-Za-z=+\-]', p))
    ]
    merged: list[str] = []
    i = 0
    while i < len(parts):
        p = parts[i]
        # Join split numeric fields: ['5.', '37f-'], ['5.', '16-'], ['1.', 'if=']
        if i + 1 < len(parts) and re.fullmatch(r"\d+[.,]?", p) and re.search(r"[A-Za-z0-9=+\-]", parts[i + 1]) \
                and (p[-1] in '.,' or parts[i + 1][0] in '.,'):
            merged.append(p + parts[i + 1])
            i += 2
            continue
        # Join trailing sign split by OCR: ['5.1', '+']
        if p in ['+', '-', '='] and merged:
            merged[-1] += p
            i += 1
            continue
        merged.append(p)
        i += 1
    amt_like = [p for p in merged if re.search(r"[.,=+\-]", p)]
    return amt_like[-2:]


def amount_tokens_after_doc(line: str) -> list[str]:
    """Backward-compatible helper."""
    m = DOC_RE.search(line)
    tail = line[m.end():] if m else line
    return amount_tokens(tail.split())


def parse_row_line(line: str) -> Optional[dict]:
    """Parse one OCR text line into row fields, or None if it has no date."""
    # re-join amounts the OCR spaced out: '1 . 17 -' -> '1.17-'
    # (only a standalone number: 'B674 .30-' must stay two tokens)
    line = re.sub(r"(?<![A-Za-z0-9.,])(\d+)\s+([.,])\s*(?=\d)|(?<![A-Za-z])(\d+)([.,])\s+(?=\d)",
                  lambda m: (m.group(1) or m.group(3)) + (m.group(2) or m.group(4)), line)
    line = re.sub(r"(\d)\s+([+\-=~])(?=\s|$)", r"\1\2", line)
    # split fields the OCR glued together: '20/07/201800003', '4181010000B674'
    line = re.sub(r"(\d{2}/\d{2}/\d{4})(?=\S)", r"\1 ", line)
    line = re.sub(r"(?<=\d{10})(?=[A-Z])", " ", line)
    tokens = line.split()
    idx, date = _find_date(tokens)
    if date is None:
        return None
    rest = tokens[idx:]

    # Skip trans no (~5 digits) and G/L code (~10 digits)
    pos = 0
    numeric_seen = 0
    while pos < len(rest) and numeric_seen < 2:
        tok = rest[pos]
        if len(tok) == 1 and not tok.isalnum():  # stray '(' / '_' noise
            pos += 1
            continue
        # a token starting with a real letter is the document number (B674),
        # not a number with look-alike letters
        # (document numbers are 4 characters; 'G0058' is a misread trans no)
        if tok[0].isalpha() and tok[0] not in 'OoIl' and (
                len(tok) <= 4 or sum(not c.isdigit() for c in tok) >= 2):
            break
        fixed = re.sub(r'[^0-9]', '', tok.translate(DIGIT_FIX))
        if len(fixed) >= 4 and len(fixed) >= len(tok) - 1 and not _is_amount_like(tok):
            # trans no + G/L glued together ('002864170500000') counts as both
            numeric_seen += 2 if len(fixed) >= 14 else 1
            pos += 1
        else:
            break
    after_gl = rest[pos:]

    # Document number: first 3-6 char alnum token before the amounts
    doc = ''
    first_amount = next((i for i, t in enumerate(after_gl) if _is_amount_like(t)), len(after_gl))
    amount_start = first_amount
    # the terminal shows capitals only, so lowercase look-alikes are digits
    lower_fix = str.maketrans({'l': '1', 'i': '1', 'o': '0'})
    zone = [(i, re.sub(r'[^A-Za-z0-9]', '', t.translate(lower_fix))) for i, t in enumerate(after_gl[:first_amount])]
    zone = [(i, t) for i, t in zone if t]
    for k, (i, tok) in enumerate(zone):
        if 3 <= len(tok) <= 6 and any(c.isdigit() for c in tok):
            doc, amount_start = tok.upper(), i + 1
            break
        if k + 1 < len(zone) and len(tok + zone[k + 1][1]) == 4:  # 'BE 74'
            doc, amount_start = (tok + zone[k + 1][1]).upper(), zone[k + 1][0] + 1
            break
    # an integer part split from its decimals ('39 .94-') belongs to the amount
    if amount_start == first_amount and first_amount > 0 and re.fullmatch(r"\d+", after_gl[first_amount - 1]):
        amount_start = first_amount - 1
    if not doc:
        m = DOC_RE.search(line)
        doc = m.group(0) if m else ''
    doc = fix_doc_number(doc)

    amounts = amount_tokens(after_gl[amount_start:] if amount_start < len(after_gl) else after_gl)
    while len(amounts) < 2:
        amounts.insert(0, '')

    return {
        'transaction_date': date,
        'pfx_document_number': doc,
        'original_amount': normalize_amount(amounts[-2]),
        'accounting_amount': normalize_amount(amounts[-1]),
        'raw_ocr_line': line,
    }


FIELDS = ('transaction_date', 'pfx_document_number', 'original_amount', 'accounting_amount')


def field_ok(field: str, value: str) -> bool:
    if field == 'transaction_date':
        date = parse_date_token(value)
        # a posting cannot be dated in the future ('2025' misread as '2028')
        return bool(date) and int(date[-4:]) <= time.localtime().tm_year
    if field == 'pfx_document_number':
        return bool(DOC_OK_RE.match(value))
    return bool(AMOUNT_OK_RE.match(value))


def row_score(row: Optional[dict]) -> int:
    """How many of doc / original / accounting look valid (max 3)."""
    if not row:
        return -1
    return sum(field_ok(f, row[f]) for f in FIELDS[1:])


def _looks_like_data_line(text: str) -> bool:
    """A line without a parsable date that still looks like a table row
    (e.g. contains a long G/L number) - worth a retry."""
    return bool(re.search(r"\d{8,}", text.translate(DIGIT_FIX))) and not re.search(r"Entity|Certif|Table", text, re.I)


# ============================================================================
# EXTRACTION
# ============================================================================

class RowCluster:
    """All readings (from different OCR passes) of one table row."""

    def __init__(self, y, box):
        self.y = y
        self.box = box
        self.readings: list[dict] = []

    def vote(self):
        """Per-field majority vote; ties go to a valid value, then to the
        earliest pass. Returns (row, needs_more_evidence)."""
        row = {}
        unsure = False
        n = len(self.readings)
        for field in FIELDS:
            counts = Counter(r[field] for r in self.readings if r[field])
            if not counts:
                row[field] = ''
                unsure = True
                continue
            order = {}
            for i, r in enumerate(self.readings):
                order.setdefault(r[field], i)
            # a valid value always beats an invalid one, then majority, then pass order
            best = max(counts, key=lambda v: (field_ok(field, v), counts[v], -order[v]))
            row[field] = best
            if counts[best] * 2 <= n or not field_ok(field, best):
                unsure = True
        # The two amount columns normally carry the same value; a mismatch is
        # a strong hint that one was misread (the last row may end in '+').
        orig, acc = row['original_amount'], row['accounting_amount']
        if orig and acc and orig != acc and not acc.endswith('+') and not orig.endswith('+'):
            unsure = True
        # raw line from the reading that agrees most with the vote
        best_reading = max(self.readings, key=lambda r: sum(r[f] == row[f] for f in FIELDS))
        row['raw_ocr_line'] = best_reading['raw_ocr_line']
        return row, unsure


def _read_rows(img, variant, region, scale, psm=None):
    """One OCR pass -> (lines, [(y_center, box, row)])."""
    prepared = prepare(img, variant, region, scale=scale)
    lines = ocr_lines(prepared, psm=psm)
    found = []
    for line in lines:
        row = parse_row_line(line.text)
        if row is not None:
            x, y, w, h = line.src_box
            found.append((y + h / 2.0, line.src_box, row))
    return lines, found, prepared


def _line_box(img, box, text_height):
    x, y, w, h = box
    ih, iw = img.shape[:2]
    pad = int(max(4, (text_height or 10) * 0.6))
    return (max(0, x - pad * 2), max(0, y - pad), min(iw, x + w + pad * 2), min(ih, y + h + pad))


def extract_page(path: Path, img=None, retry=True):
    """OCR one screenshot. Returns (rows, cr_table, lines_for_preview).

    With retry=True the page is read with every variant in OCRSettings.PASSES
    and each field is decided by vote; rows where the passes disagree (or a
    field is invalid) get extra single-line readings before the final vote.
    """
    if img is None:
        img = load_image(path)
    primary = _cfg(ocr, 'PRIMARY_VARIANT', 'binary')
    if primary == 'raw':
        region, text_height, scale = None, None, 1.0
    else:
        region = find_terminal_region(img)
        x0, y0, x1, y1 = region
        text_height = estimate_text_height(remove_rule_lines(img[y0:y1, x0:x1]).max(axis=2))
        scale = compute_scale(text_height)

    if current_engine() == 'rapidocr':
        rapid_passes = list(_cfg(ocr, 'RAPIDOCR_PASSES', ['gray']))
        primary = rapid_passes[0]
        passes = rapid_passes if retry else rapid_passes[:1]
    else:
        passes = [primary]
        if retry and primary != 'raw':
            passes += [v for v in _cfg(ocr, 'PASSES', ['binary', 'gray']) if v != primary]

    clusters: list[RowCluster] = []
    tolerance = max(3.0, (text_height or 12) * 0.7)
    primary_lines = []
    cr_votes = Counter()

    def add(y, box, row):
        for c in clusters:
            if abs(c.y - y) <= tolerance:
                c.readings.append(row)
                return
        c = RowCluster(y, box)
        c.readings.append(row)
        clusters.append(c)

    for i, variant in enumerate(passes):
        lines, found, _ = _read_rows(img, variant, region, scale)
        if i == 0:
            primary_lines = lines
        for line in lines:
            m = CR_RE.search(line.text)
            if m:
                cr_votes[normalize_cr_table(m.group(1))] += 1
                break
        for y, box, row in found:
            add(y, box, row)
        if i == 0 and retry:
            # data-looking lines with no readable date: keep a slot for them
            for line in lines:
                if _looks_like_data_line(line.text) and parse_row_line(line.text) is None:
                    x, y, w, h = line.src_box
                    if not any(abs(c.y - (y + h / 2.0)) <= tolerance for c in clusters):
                        clusters.append(RowCluster(y + h / 2.0, line.src_box))

    rows = []
    retry_lines = retry and _cfg(ocr, 'RETRY_FAILED_LINES', True)
    retry_variants = _cfg(ocr, 'RETRY_VARIANTS', ['color', 'gray', 'binary'])
    for c in sorted(clusters, key=lambda c: c.y):
        row, unsure = c.vote() if c.readings else (None, True)
        if unsure and retry_lines:
            # extra single-line readings, one at a time, until the vote settles
            box = _line_box(img, c.box, text_height)
            attempts = [(f, v) for f in (1.25, 0.85, 1.5) for v in retry_variants]
            max_reads = int(_cfg(ocr, 'RAPIDOCR_RETRY_MAX_READS' if current_engine() == 'rapidocr' else 'RETRY_MAX_READS', 4))
            for factor, variant in attempts[:max_reads]:
                _, found, _ = _read_rows(img, variant, box, scale * factor, psm='7')
                for _, _, alt in found[:1]:
                    c.readings.append(alt)
                row, unsure = c.vote() if c.readings else (None, True)
                if row and not unsure:
                    break
        if row:
            rows.append(row)

    # prefer a complete 4-character code, then the most frequent reading
    cr = max(cr_votes, key=lambda v: (len(v) == 4, cr_votes[v])) if cr_votes else ''
    for row_no, row in enumerate(rows, 1):
        row['source_image'] = Path(path).name
        row['cr_table'] = cr
        row['row_no'] = str(row_no)
    return rows, cr, primary_lines


DOC_FIRST_CHAR_FIX = {'8': 'B', '5': 'S', '0': 'O', '6': 'G', '2': 'Z', '7': 'T', '1': 'I'}


def fix_doc_number(doc: str) -> str:
    """Document numbers start with a letter (B674, T642, BZU1): repair a
    leading digit look-alike such as 8522 -> B522."""
    if doc and _cfg(ocr, 'DOC_STARTS_WITH_LETTER', True) and doc[0] in DOC_FIRST_CHAR_FIX:
        return DOC_FIRST_CHAR_FIX[doc[0]] + doc[1:]
    return doc


LOOKALIKES = [set(p) for p in ('6EGB8', '5S', '8B', '0OQD', '7T', '1IL', '2Z', '4A')]


def _lookalike_one_off(a: str, b: str) -> bool:
    if len(a) != len(b):
        return False
    diffs = [(x, y) for x, y in zip(a, b) if x != y]
    return len(diffs) == 1 and any(diffs[0][0] in g and diffs[0][1] in g for g in LOOKALIKES)


def snap_doc_numbers(rows: list[dict[str, str]]) -> list[str]:
    """Replace a rare document number with a much more frequent one in the
    same batch when they differ by one look-alike character (BE74 -> B674).
    Returns human-readable notes of what was changed."""
    if not _cfg(ocr, 'SNAP_DOC_NUMBERS', True):
        return []
    counts = Counter(r['pfx_document_number'] for r in rows if r['pfx_document_number'])
    notes = []
    mapping = {}
    for doc, n in counts.items():
        best = None
        for other, m in counts.most_common():
            if other != doc and m >= max(3, 3 * n) and _lookalike_one_off(doc, other):
                best = other
                break
        if best:
            mapping[doc] = best
    # resolve chains (BET4 -> BE74 -> B674)
    for doc in list(mapping):
        target, seen = mapping[doc], {doc}
        while target in mapping and target not in seen:
            seen.add(target)
            target = mapping[target]
        mapping[doc] = target
    notes = [f"{d} -> {t} ({counts[d]} row(s); '{t}' seen {counts[t]}x)" for d, t in mapping.items()]
    for r in rows:
        if r['pfx_document_number'] in mapping:
            r['pfx_document_number'] = mapping[r['pfx_document_number']]
    return notes


def extract_rows(path: Path) -> list[dict[str, str]]:
    """Extract table rows from an image."""
    rows, _, _ = extract_page(path)
    return rows


def page_years(img) -> list[int]:
    """Fast single-pass scan used during capture: years of the dated rows on
    screen, top-to-bottom."""
    rows, _, _ = extract_page(Path('screen.png'), img=img, retry=False)
    return [int(r['transaction_date'][-4:]) for r in rows]


def filter_rows_by_year(rows: Iterable[dict[str, str]], year: Optional[str]) -> list[dict[str, str]]:
    """Filter rows by year."""
    rows = list(rows)
    if year is None:
        return rows
    return [row for row in rows if row['transaction_date'][-4:] == year]


def harmonize_cr_tables(rows: list[dict[str, str]]) -> None:
    """Pages of the same section share one C/R table: use the majority reading
    so a single misread page does not split a section."""
    by_section: dict[str, Counter] = {}
    for row in rows:
        m = SECTION_RE.match(row['source_image'])
        if m and row['cr_table']:
            by_section.setdefault(m.group(1).lower(), Counter())[row['cr_table']] += 1
    for row in rows:
        m = SECTION_RE.match(row['source_image'])
        if m and m.group(1).lower() in by_section:
            row['cr_table'] = by_section[m.group(1).lower()].most_common(1)[0][0]


# ============================================================================
# IMAGE COLLECTION
# ============================================================================

def collect_images_from_folder(folder: Path, recursive: bool = False) -> list[Path]:
    """Return image files from a folder in stable sorted order."""
    if not folder.exists():
        raise FileNotFoundError(f"Folder does not exist: {folder}")
    if not folder.is_dir():
        raise NotADirectoryError(f"Not a folder: {folder}")

    iterator = folder.rglob('*') if recursive else folder.iterdir()
    images = [
        p for p in iterator
        if p.is_file() and p.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS
    ]
    return sorted(images, key=lambda p: str(p).lower())


# ============================================================================
# PREVIEW
# ============================================================================

def save_masked_preview(source_image_path, lines=None, show_bboxes=True, grayscale=False):
    """Save a masked preview with the OCR boxes from the extraction pass."""
    try:
        from PIL import Image, ImageDraw, ImageFont

        preview_dir = _cfg(preprocessing, 'MASKED_PREVIEW_DIR', 'masked_inspection')
        os.makedirs(preview_dir, exist_ok=True)
        stem, ext = os.path.splitext(os.path.basename(source_image_path))
        preview_path = os.path.join(preview_dir, f"{stem}_masked{ext or '.png'}")

        img = Image.open(source_image_path).convert('RGB')
        if grayscale:
            img = img.convert('L').convert('RGB')

        width, height = img.size
        draw = ImageDraw.Draw(img)
        if _cfg(preprocessing, 'APPLY_VERTICAL_MASK', True):
            top_px = int(height * max(0.0, min(1.0, _cfg(preprocessing, 'MASK_TOP_RATIO', 0.33))))
            bottom_px = int(height * max(0.0, min(1.0, _cfg(preprocessing, 'MASK_BOTTOM_RATIO', 0.15))))
            if top_px > 0:
                draw.rectangle([0, 0, width - 1, min(top_px - 1, height - 1)], fill=(0, 0, 0))
            if bottom_px > 0:
                draw.rectangle([0, max(0, height - bottom_px), width - 1, height - 1], fill=(0, 0, 0))

        if show_bboxes and lines:
            try:
                font = ImageFont.truetype("arial.ttf", 11)
            except Exception:
                font = ImageFont.load_default()
            for line in lines:
                for word in line.words:
                    conf = word['conf']
                    color = (0, 200, 0) if conf >= 80 else (220, 180, 0) if conf >= 50 else (220, 0, 0)
                    sx, sy, sw, sh = line.prepared.to_source(
                        word['left'], word['top'], word['width'], word['height'])
                    draw.rectangle([sx, sy, sx + sw, sy + sh], outline=color, width=1)
                    draw.text((sx, max(0, sy - 12)), f"{conf:.0f}%", fill=color, font=font)

        img.save(preview_path)
        return preview_path
    except Exception as e:
        print(f"  Warning: Could not save masked preview: {e}")
        return None


# ============================================================================
# OUTPUT
# ============================================================================

def _columns():
    return _cfg(output, 'OUTPUT_COLUMNS', DEFAULT_COLUMNS)


def write_csv(rows: Iterable[dict[str, str]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', newline='', encoding=_cfg(output, 'CSV_ENCODING', 'utf-8')) as f:
        writer = csv.DictWriter(f, fieldnames=_columns(), extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)


def write_xlsx(rows: Iterable[dict[str, str]], path: Path) -> None:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
    except ImportError as exc:
        raise RuntimeError("Excel export requires openpyxl: pip install openpyxl") from exc

    columns = _columns()
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = 'Extracted Data'
    ws.append(columns)
    for row in rows:
        ws.append([row.get(col, '') for col in columns])

    header_fill = PatternFill('solid', fgColor='D9EAF7')
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
    widths = {'A': 22, 'B': 12, 'C': 8, 'D': 18, 'E': 22, 'F': 16, 'G': 18, 'H': 100}
    for col, width in widths.items():
        ws.column_dimensions[col].width = width
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions
    wb.save(path)


def print_debug_summary(per_file_stats, selected_year, csv_out, xlsx_out) -> None:
    """Print a compact per-file extraction summary."""
    if not per_file_stats:
        return
    year_label = 'ALL' if selected_year is None else selected_year
    headers = ['#', 'Filename', 'C/R Table', 'Rows', f'Rows ({year_label})', 'Check', 'Sec']

    table_rows = []
    total_extracted = total_filtered = 0
    for idx, item in enumerate(per_file_stats, 1):
        total_extracted += item['extracted']
        total_filtered += item['filtered']
        table_rows.append([
            str(idx), Path(str(item['image'])).name[-42:], item.get('cr') or '-',
            str(item['extracted']), str(item['filtered']),
            str(item.get('suspect', 0)) if item.get('suspect') else 'ok',
            f"{item.get('seconds', 0):.1f}",
        ])
    total_row = ['', 'TOTAL', '', str(total_extracted), str(total_filtered), '', '']
    all_rows = [headers] + table_rows + [total_row]
    widths = [max(len(r[i]) for r in all_rows) for i in range(len(headers))]

    def fmt(row):
        return ' | '.join(row[i].ljust(widths[i]) for i in range(len(row)))

    rule = '-+-'.join('-' * w for w in widths)
    print('\nOCR extraction debug summary')
    print(f'Year filter : {year_label}')
    print(f'CSV output  : {csv_out}')
    if xlsx_out is not None:
        print(f'Excel output: {xlsx_out}')
    print("'Check' = rows whose doc/amount still failed validation (review raw_ocr_line)")
    print()
    print(fmt(headers))
    print(rule)
    for row in table_rows:
        print(fmt(row))
    print(rule)
    print(fmt(total_row))
    print()


# ============================================================================
# MAIN
# ============================================================================

def default_workers() -> int:
    configured = int(_cfg(batch, 'WORKERS', 0) or 0)
    if configured > 0:
        return configured
    cpus = os.cpu_count() or 2
    if current_engine() == 'rapidocr':
        # ONNX Runtime already uses several threads per image
        return 1
    return max(1, min(8, cpus - 2))


def process_images(
    image_files: list[Path],
    output_csv=None,
    output_xlsx=None,
    year_filter_value=None,
    no_debug=False,
    no_preview=False,
    workers=None,
):
    """OCR a list of images (in parallel) and write the combined output."""
    start_time = time.time()
    try:
        engine = ensure_engine()
    except EngineUnavailable as e:
        print(f"ERROR: {e}")
        sys.exit(2)
    workers = workers or default_workers()
    workers = max(1, min(workers, len(image_files)))
    print(f"OCR engine: {engine}")

    if year_filter_value:
        print(f"\n*** YEAR FILTER: exporting only rows from {year_filter_value} ***")
    print(f"\nProcessing {len(image_files)} image(s) with {workers} parallel worker(s)...")
    print("-" * CONSOLE_WIDTH)

    show_bboxes = _cfg(preprocessing, 'MASKED_PREVIEW_SHOW_BBOXES', True)
    use_grayscale = _cfg(preprocessing, 'MASKED_PREVIEW_GRAYSCALE', False)
    save_preview = (not no_preview) and _cfg(preprocessing, 'SAVE_MASKED_PREVIEW', True)

    def work(image_path):
        t0 = time.time()
        rows, cr, lines = extract_page(image_path)
        if save_preview:
            save_masked_preview(str(image_path), lines, show_bboxes=show_bboxes, grayscale=use_grayscale)
        return rows, cr, time.time() - t0

    results: dict[Path, tuple] = {}
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, p): p for p in image_files}
        for fut in as_completed(futures):
            image_path = futures[fut]
            done += 1
            try:
                rows, cr, secs = fut.result()
                results[image_path] = (rows, cr, secs, None)
                kept = len(filter_rows_by_year(rows, year_filter_value))
                print(f"[{done}/{len(image_files)}] {image_path.name}: C/R {cr or '-'}, "
                      f"{len(rows)} rows ({kept} kept) in {secs:.1f}s")
            except Exception as e:
                results[image_path] = ([], '', 0.0, e)
                print(f"[{done}/{len(image_files)}] {image_path.name}: ERROR {e}")

    all_rows: list[dict[str, str]] = []
    per_file_stats = []
    for image_path in image_files:  # keep original page order in the output
        rows, cr, secs, err = results[image_path]
        all_rows.extend(rows)
        per_file_stats.append({
            'image': image_path,
            'cr': cr,
            'extracted': len(rows),
            'filtered': len(filter_rows_by_year(rows, year_filter_value)),
            'suspect': sum(1 for r in rows if row_score(r) < 3),
            'seconds': secs,
        })

    harmonize_cr_tables(all_rows)
    for note in snap_doc_numbers(all_rows):
        print(f"  Doc no. corrected: {note}")
    filtered_all_rows = filter_rows_by_year(all_rows, year_filter_value)

    if output_csv is None:
        suffix = 'all_years' if year_filter_value is None else year_filter_value
        output_csv = Path(f'terminal_ocr_output_{suffix}.csv')
    output_csv = Path(output_csv)
    xlsx_out = Path(output_xlsx) if output_xlsx else None

    write_csv(filtered_all_rows, output_csv)
    if xlsx_out:
        write_xlsx(filtered_all_rows, xlsx_out)

    if not no_debug:
        print_debug_summary(per_file_stats, year_filter_value, output_csv, xlsx_out)

    elapsed = time.time() - start_time
    year_label = 'all years' if year_filter_value is None else year_filter_value
    print(f"\nExtracted {len(all_rows)} rows from {len(image_files)} image(s).")
    print(f"Exported {len(filtered_all_rows)} row(s) for {year_label} -> {output_csv}")
    if xlsx_out:
        print(f"Excel export -> {xlsx_out}")
    if _cfg(logging, 'SHOW_TIMING', True):
        print(f"Processing time: {elapsed:.2f} seconds")
    return elapsed, len(filtered_all_rows)


def clear_preview_dir():
    preview_dir = _cfg(preprocessing, 'MASKED_PREVIEW_DIR', 'masked_inspection')
    if os.path.isdir(preview_dir):
        for name in os.listdir(preview_dir):
            file_path = os.path.join(preview_dir, name)
            if os.path.isfile(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass


def main(input_image=None, year_filter_value=None, output_csv=None, output_xlsx=None,
         no_debug=False, no_preview=False, workers=None):
    """Single image mode."""
    print("=" * CONSOLE_WIDTH)
    print(" " * 15 + "OCR TABLE EXTRACTION")
    print("=" * CONSOLE_WIDTH)
    image = Path(input_image or _cfg(paths, 'DEFAULT_INPUT_IMAGE', 'frame_0015.png'))
    if not image.exists():
        print(f"  Error: Image not found: {image}")
        return
    return process_images([image], output_csv, output_xlsx, year_filter_value,
                          no_debug, no_preview, workers=1)


def batch_process_images(input_folder=None, output_csv=None, output_xlsx=None,
                         year_filter_value=None, recursive=False, no_debug=False,
                         no_preview=False, workers=None):
    """Process all images in a folder and combine results into a single CSV."""
    print("=" * CONSOLE_WIDTH)
    print(" " * 15 + "BATCH OCR PROCESSING")
    print("=" * CONSOLE_WIDTH)

    input_folder = Path(input_folder or _cfg(paths, 'DEFAULT_INPUT_FOLDER', 'frames_masked'))
    clear_preview_dir()
    try:
        image_files = collect_images_from_folder(input_folder, recursive=recursive)
    except (FileNotFoundError, NotADirectoryError) as e:
        print(f"Error: {e}")
        return
    if not image_files:
        print(f"No images found in: {input_folder}")
        return
    return process_images(image_files, output_csv, output_xlsx, year_filter_value,
                          no_debug, no_preview, workers)


# ============================================================================
# CLI
# ============================================================================

def _parse_cli_args():
    import argparse

    ap = argparse.ArgumentParser(
        description='Extract terminal table rows from screenshots and export to CSV/Excel.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
EXAMPLES:
  python extract.py image.png --year 2025
  python extract.py --batch --folder ./captured_screens --year 2025 --xlsx out.xlsx
  python extract.py --batch --folder ./captured_screens --workers 4
        """,
    )
    ap.add_argument('images', nargs='*', type=Path, help='Screenshot image paths')
    ap.add_argument('--batch', action='store_true', help='Batch process all images in folder')
    ap.add_argument('--folder', '--foldername', type=Path, default=None, help='Folder of screenshots')
    ap.add_argument('--recursive', action='store_true', help='Scan subfolders recursively')
    ap.add_argument('--year', '--year-filter', dest='year', type=str,
                    help='4-digit transaction year to export. Use ALL (or leave out) for every year.')
    ap.add_argument('--csv', type=Path, default=None, help='CSV output path')
    ap.add_argument('--xlsx', type=Path, default=None, help='Optional Excel .xlsx output path')
    ap.add_argument('--workers', type=int, default=None, help='Parallel OCR workers (default: auto)')
    ap.add_argument('--engine', choices=ENGINES, default=None,
                    help='OCR engine: tesseract (default), rapidocr, template')
    ap.add_argument('--no-prompt', action='store_true', help='(kept for compatibility)')
    ap.add_argument('--no-debug', action='store_true', help='Turn off per-file debug summary')
    ap.add_argument('--debug', action='store_true', help='Force per-file debug summary on')
    ap.add_argument('--no-preprocess', action='store_true',
                    help='OCR the raw screenshot (legacy behaviour, no crop/rescale)')
    ap.add_argument('--grayscale-only', action='store_true',
                    help='Use grayscale instead of black/white thresholding for the main pass')
    ap.add_argument('--no-retry', action='store_true', help='Do not re-read lines that fail validation')
    ap.add_argument('--mask-top', type=float, default=None, help='Preview mask top %% (0-100)')
    ap.add_argument('--mask-bottom', type=float, default=None, help='Preview mask bottom %% (0-100)')
    ap.add_argument('--preview-grayscale', action='store_true', help='Save preview in grayscale')
    ap.add_argument('--no-preview-bboxes', action='store_true', help='No OCR boxes on preview')
    ap.add_argument('--no-preview', action='store_true', help='Do not save preview images')
    return ap.parse_args()


def _apply_cli_overrides(args):
    if args.engine:
        ocr.ENGINE = args.engine
    if args.no_preprocess:
        ocr.PRIMARY_VARIANT = 'raw'
    elif args.grayscale_only:
        ocr.PRIMARY_VARIANT = 'gray'
    if args.no_retry:
        ocr.RETRY_FAILED_LINES = False
    if args.mask_top is not None:
        preprocessing.MASK_TOP_RATIO = max(0.0, min(100.0, args.mask_top)) / 100.0
    if args.mask_bottom is not None:
        preprocessing.MASK_BOTTOM_RATIO = max(0.0, min(100.0, args.mask_bottom)) / 100.0
    if args.mask_top == 0 and args.mask_bottom == 0:
        preprocessing.APPLY_VERTICAL_MASK = False
    if args.preview_grayscale:
        preprocessing.MASKED_PREVIEW_GRAYSCALE = True
    if args.no_preview_bboxes:
        preprocessing.MASKED_PREVIEW_SHOW_BBOXES = False


if __name__ == "__main__":
    args = _parse_cli_args()

    selected_year = None
    if args.year and args.year.strip():
        value = args.year.strip()
        if value.lower() in {'all', 'a', '*'}:
            selected_year = None
        elif YEAR_RE.fullmatch(value):
            selected_year = value
        else:
            print(f"Invalid --year value: {args.year!r}. Use a 4-digit year or ALL.")
            sys.exit(1)

    _apply_cli_overrides(args)
    no_debug = args.no_debug and not args.debug

    if args.batch or args.folder:
        batch_process_images(
            input_folder=args.folder, output_csv=args.csv, output_xlsx=args.xlsx,
            year_filter_value=selected_year, recursive=args.recursive,
            no_debug=no_debug, no_preview=args.no_preview, workers=args.workers,
        )
    elif len(args.images) > 1:
        process_images(args.images, args.csv, args.xlsx, selected_year,
                       no_debug, args.no_preview, args.workers)
    else:
        main(
            input_image=args.images[0] if args.images else None,
            year_filter_value=selected_year, output_csv=args.csv, output_xlsx=args.xlsx,
            no_debug=no_debug, no_preview=args.no_preview,
        )
