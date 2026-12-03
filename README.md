# FTCS - Financial Table Capture System

OCR-powered table extraction utility for accounting-style terminal screenshots. Converts green-on-black terminal images into structured CSV and Excel output using Tesseract OCR with rule-based post-processing.

## What's new in v6 (branch `fix/year-filter-ocr-robustness`)

Changes made after client feedback (slow runs; rows missed when the terminal font changes):

- **Target Year in the GUI** (Capture Settings tab). The year is passed to the extractor, so only that year is exported.
- **Skip older pages while capturing.** Records are listed newest-first, so once a page only shows years older than the Target Year, the rest of that section is skipped (toggle under the year field).
- **About 5x faster OCR.** Images are processed in parallel (`--workers`, default: CPU threads − 2, max 8), and the preview reuses the extraction pass instead of running Tesseract a second time.
- **Text-size normalization (font changes).** Each screenshot is cropped to the terminal area and rescaled so the text is always about 30 px tall. This keeps small fonts and small windows readable.
- **Two OCR passes with voting.** Black/white and grayscale readings vote on each field. Rows where the passes disagree are re-read line by line.
- **Tolerant parsing.** Dates are still found when `/` is read as `7` (`01709/2025`); before, those rows were silently dropped. Document numbers are read from the column position, so `BZU1` is found, and C/R codes like `7AAC` and `VI07` are kept intact.
- **Doc-number repair.** A leading `8` becomes `B` (`8522` → `B522`), and rare look-alike variants are snapped to the common value in the batch (`BE74` → `B674`). Every correction is printed in the log.
- The GUI log now streams extractor progress live, and the Windows encoding crash (`UnicodeEncodeError`) is fixed.
- The `Check` column in the summary counts rows whose doc/amount still failed validation; review their `raw_ocr_line`.

### Start Capture flow

1. Choose the policy in the terminal by hand, as before.
2. In the tool, pick the terminal window once with **Select...**, set **Target Year** and **OCR Engine**, then click **Start Capture**.
3. The tool checks that the OCR engine is ready, installing it on first use if needed.
4. A large red on-screen countdown asks the user to **let go of the mouse and keyboard** (in English and Malay). If the mouse is still moving at the end, the countdown waits up to 5 extra seconds. **Cancel** or **Stop Capture** aborts.
5. The tool restores the terminal window if it is minimized, brings it to the front, and checks it really is in front. If the window was reopened, it is found again by title. Before every key press it re-checks focus; if it can't get the window back, it stops, so keys are never sent to another program.
6. Pages are captured, then OCR runs and the CSV is written.

### OCR engines

| Engine | Notes |
|--------|-------|
| `tesseract` (default) | Needs Tesseract installed. Two passes with voting; best results so far. |
| `rapidocr` | No separate program to install: `pip install rapidocr_onnxruntime` runs automatically the first time it is selected (needs internet once). Slower per page. |
| `template` | Character template matching for the fixed terminal font. Enabled after calibration from a recorded session. |

If the chosen engine is unavailable, the tool logs why and falls back to the other one. CLI: `--engine tesseract|rapidocr|template`.

To go back to the previous behaviour for one run: `python extract.py ... --no-preprocess` (raw screenshot, single pass).

## Features

- **Direct pytesseract integration** — Uses Python binding for Tesseract instead of subprocess calls
- **Smart amount normalization** — Handles terminal-font OCR confusion (I→1, O→0, T→7, etc.)
- **C/R table code normalization** — Fixes common OCR errors in 4-character table codes
- **Year filtering** — Extract only rows matching a specific year (`--year YYYY`)
- **Batch processing** — Process entire folders of images into a single combined CSV
- **Direct Excel export** — Native `.xlsx` output without intermediate scripts
- **Debug summary** — Per-file extraction statistics in a terminal-friendly table
- **Multi-format support** — PNG, JPG, JPEG, BMP, TIFF, WEBP
- **Fully configurable** — All OCR, preprocessing, cleaning, and path settings in `settings.py`

## Project Structure

```
ftcs-final/
├── extract.py                  # Main extraction pipeline (single + batch modes)
├── settings.py                 # Centralized configuration (OCR, preprocessing, paths, etc.)
├── automgui.py                 # GUI automation for screen capture workflows
├── automation_config.json      # Automation parameters (scroll delay, SSIM tolerance)
├── requirements.txt            # Python dependencies
├── section_001_page_001.png    # Sample input image
├── error.log                   # Error log from previous runs
└── README.md                   # This file
```

## Requirements

- **Python 3.8+**
- **[Tesseract OCR](https://github.com/tesseract-ocr/tesseract)** installed and available in `PATH`

  On Windows, you can also set the path explicitly in `settings.py`:
  ```python
  class OCRSettings:
      TESSERACT_PATH = r'C:\Program Files\Tesseract-OCR\tesseract.exe'
  ```

## Installation

```bash
# Clone the repository
git clone <repo-url> ftcs-final
cd ftcs-final

# Install dependencies
pip install -r requirements.txt

# Verify Tesseract is installed
tesseract --version
```

**Dependencies:**
| Package | Purpose |
|---------|---------|
| `pytesseract` | Python binding for Tesseract OCR |
| `opencv-python` | Image loading and processing |
| `Pillow` | Image preprocessing (binarization, masking, sharpening) |
| `openpyxl` | Excel `.xlsx` file generation |
| `numpy` | Array operations for image processing |
| `scikit-image` | Structural similarity (SSIM) comparison |
| `pyautogui` | GUI automation for screen capture |
| `PyGetWindow` | Window management for automation |

## Usage

### Single Image

```bash
# Basic extraction (outputs to terminal_ocr_output_all_years.csv)
python extract.py image.png

# With year filter
python extract.py image.png --year 2025

# With Excel export
python extract.py image.png --xlsx output.xlsx

# Custom CSV output path
python extract.py image.png --csv my_output.csv
```

### Batch Processing

```bash
# Process folder
python extract.py --batch --folder ./images

# Process with year filter
python extract.py --batch --folder ./images --year 2025

# Process with explicit output
python extract.py --batch --folder ./images combined_output.csv --xlsx output.xlsx

# Use defaults from settings.py
python extract.py --batch

# Recursive folder scan
python extract.py --batch --folder ./images --recursive
```

### CLI Options

| Option | Description |
|--------|-------------|
| `images` | Positional screenshot image paths |
| `--batch` | Batch process all images in folder |
| `--folder PATH` | Folder containing screenshot images |
| `--recursive` | Scan subfolders recursively (with `--batch`) |
| `--year YYYY` | Filter results to specified year. Use `ALL` for all years |
| `--csv PATH` | CSV output path |
| `--xlsx PATH` | Excel `.xlsx` output path |
| `--no-prompt` | Do not ask for year; export all years unless `--year` is supplied |
| `--no-debug` | Turn off per-file terminal debug summary |
| `--workers N` | Number of images OCR'd in parallel (default auto) |
| `--no-retry` | Single pass only, no voting or line re-reads (fastest, less accurate) |
| `--no-preprocess` | Legacy mode: OCR the raw screenshot without crop/rescale |
| `--grayscale-only` | Use grayscale instead of black/white for the main pass |
| `--year-filter YYYY` | Same as `--year` |
| `--debug` | Force per-file terminal debug summary on |

## Output Files

| File | Description |
|------|-------------|
| `terminal_ocr_output_{year}.csv` | CSV output (single or batch mode) |
| `terminal_ocr_output_all_years.csv` | CSV output when no year filter |
| `{name}.xlsx` | Excel output (when `--xlsx` is specified) |

### Output Columns

| Column | Description |
|--------|-------------|
| `source_image` | Source image filename |
| `cr_table` | Cash receipts table identifier |
| `row_no` | Row number within the image |
| `transaction_date` | Transaction date (DD/MM/YYYY) |
| `pfx_document_number` | Document number (e.g., `B674`) |
| `original_amount` | Original transaction amount |
| `accounting_amount` | Accounted amount |
| `raw_ocr_line` | Raw OCR text line for verification |

## Configuration

All settings are centralized in `settings.py`. Key configuration classes:

### `OCRSettings`
- `CONFIDENCE_THRESHOLD` — Minimum OCR confidence (0–100, default: 15)
- `PSM_MODE` — Tesseract page segmentation mode (default: `6`)
- `OCR_ENGINE_MODE` — Tesseract engine mode (default: 3 = auto)
- `TESSERACT_PATH` — Explicit Tesseract executable path

- `TARGET_TEXT_HEIGHT` — Text height (px) screenshots are rescaled to (default: 30)
- `PASSES` — Preprocessing variants that vote on every field (default: `['binary', 'gray']`)
- `RETRY_FAILED_LINES` / `RETRY_VARIANTS` / `RETRY_MAX_READS` — Line re-reads for uncertain rows
- `DOC_STARTS_WITH_LETTER`, `SNAP_DOC_NUMBERS` — Document number repair (see above)

`BatchSettings.WORKERS` — Parallel OCR workers (0 = auto)

### `PreprocessingSettings`
- `AUTO_CROP_TERMINAL` — Crop to the dark terminal area before OCR (default: `True`)
- `PIL_THRESHOLD` — Binarization threshold (0–255, default: 122)
- `CONTRAST_ENHANCEMENT` — Contrast multiplier (default: 1.2)
- `APPLY_SHARPENING` — Enable sharpening filter (default: `True`)
- `APPLY_BINARIZATION` — Enable black/white thresholding (default: `True`)
- `APPLY_VERTICAL_MASK` — Enable top/bottom masking (default: `True`)
- `MASK_TOP_RATIO` / `MASK_BOTTOM_RATIO` — Mask proportions (default: 0.33 / 0.15)
- `SAVE_MASKED_PREVIEW` — Save preview images for inspection (default: `True`)
- `MASKED_PREVIEW_SHOW_BBOXES` — Draw OCR confidence boxes on preview (default: `True`)

### `ErrorCorrectionSettings`
- `AMOUNT_CHAR_TRANSLATION` — Character mapping for amount normalization (I→1, O→0, T→7, etc.)

### `OutputSettings`
- `OUTPUT_COLUMNS` — Column names for CSV/Excel export

### `PathSettings`
- `DEFAULT_INPUT_IMAGE` — Default image for single mode
- `DEFAULT_INPUT_FOLDER` — Default folder for batch mode
- `SUPPORTED_IMAGE_FORMATS` — List of supported image glob patterns

Run `python settings.py` to view all current settings.

## Amount Normalization

The OCR routine includes sophisticated amount normalization for terminal-font screenshots:

| OCR Reading | Normalized | Explanation |
|-------------|------------|-------------|
| `5. 3f=` | `5.37-` | Space removed, f→7, =→- |
| `5.1 +` | `5.1+` | Preserved as-is |
| `1.if=` | `1.17-` | i→1, f→7, =→- |
| `5.t5-` | `5.75-` | t→7 |
| `23.T1-` | `23.71-` | T→7 |

## Troubleshooting

### `tesseract: command not found`
Install Tesseract OCR and ensure it's in your system `PATH`, or set `OCRSettings.TESSERACT_PATH` in `settings.py`.

### `pytesseract` not found
```bash
pip install pytesseract
```

### Low extraction quality
- Adjust `CONFIDENCE_THRESHOLD` (lower to capture more text, higher to reduce noise)
- Check `masked_inspection/` preview images to verify preprocessing
- Review `raw_ocr_line` column in output to see original OCR text

### No rows in output
- Verify input image contains a recognizable table format
- Try without `--year` filter
- Check that dates contain `/` in DD/MM/YYYY format

### UnicodeEncodeError on Windows
The script includes a safe print wrapper for ASCII fallback. If issues persist, set `PYTHONIOENCODING=utf-8` before running.

## Architecture Notes

- Uses `pytesseract` Python binding for direct Tesseract integration
- Image loading via `cv2.imread()` for better format support
- Regex-based row extraction with DATE_RE, DOC_RE, CR_RE patterns
- Amount normalization with character translation table for terminal-font OCR confusion
- Debug summary table for per-file extraction statistics

## License

See repository for license information.
