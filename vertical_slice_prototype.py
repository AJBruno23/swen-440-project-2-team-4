import hashlib
import os
import time
import requests

DM_URL     = "https://seappserver1.se.rit.edu/DMService"
OCR_URL    = "https://seappserver1.se.rit.edu/OCRService"
PARSER_URL = "https://seappserver1.se.rit.edu/parserservice"

OCR_LIB     = "std"   # Change to "pro" if standard OCR output is noisy
ALLOWED_EXT = {".png", ".jpg", ".jpeg"}
MAX_RETRIES = 3

raw_db = {}        # content_hash -> {filename, bytes, status, attempts, last_error}
queue = []         # list of content_hashes waiting for processing
applicant_db = {}  # content_hash -> parsed_fields (1:1 key prevents duplicates)


def validate_file(filename: str, data: bytes) -> None:
    ext = os.path.splitext(filename.lower())[1]
    is_png = ext == ".png" and data.startswith(b"\x89PNG\r\n\x1a\n")
    is_jpg = ext in {".jpg", ".jpeg"} and data.startswith(b"\xff\xd8\xff")
    if ext not in ALLOWED_EXT or not (is_png or is_jpg):
        raise ValueError(
            f"Unsupported or invalid file '{filename}'. Submit a valid .png or .jpg file."
        )


def submit_document(filename: str, data: bytes) -> tuple[str, bool]:
    """Validates, persists raw bytes, and enqueues. Returns (doc_id, is_duplicate)."""
    validate_file(filename, data)  # Fails fast before any DB write
    doc_id = hashlib.sha256(data).hexdigest()
    if doc_id in raw_db:
        return doc_id, True  # Already saved; do not duplicate raw or queued entry

    raw_db[doc_id] = {
        "filename": filename,
        "bytes": data,
        "status": "WAITING_FOR_OCR",
        "attempts": 0,
        "last_error": None,
    }
    queue.append(doc_id)
    return doc_id, False


def extract_filename(item) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        for key in ("FileName", "fileName", "Name", "name", "FilePath", "filePath"):
            if isinstance(item.get(key), str):
                return item[key]
        for val in item.values():
            if isinstance(val, str) and "." in val:
                return val
    return ""


def extract_ocr_text(ocr_resp: requests.Response) -> str:
    """Unwraps plain-text, JSON string, JSON dict, or JSON list OCR responses."""
    try:
        data = ocr_resp.json()
    except ValueError:
        return ocr_resp.text

    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        preferred = {"text", "extractedtext", "filecontents", "filetext", "content", "result", "data", "ocrresult"}
        for k, v in data.items():
            if isinstance(v, str) and v.strip() and k.lower() in preferred:
                return v
        # Fallback: pick the longest string value in the JSON object
        str_vals = [v for v in data.values() if isinstance(v, str) and v.strip()]
        if str_vals:
            return max(str_vals, key=len)
    if isinstance(data, list):
        parts = [str(x) for x in data if x]
        if parts:
            return "\n".join(parts)
    return ocr_resp.text


def ingest_one_from_dm(exclude: set = frozenset()) -> tuple[str, str, bytes]:
    resp = requests.get(
        f"{DM_URL}/api/ListFiles",
        headers={"Accept": "application/json"},
        timeout=15,
    )
    resp.raise_for_status()
    payload = resp.json()

    items = payload if isinstance(payload, list) else next((v for v in payload.values() if isinstance(v, list)), [])
    filenames = [extract_filename(item) for item in items]
    supported = [f for f in filenames if os.path.splitext(f.lower())[1] in ALLOWED_EXT and f not in exclude]

    # Prefer Page_001 (header/contact fields for ReadForm) over continuation pages like Page_002
    fname = next((f for f in supported if "page_001" in f.lower()), supported[0] if supported else None)
    if not fname:
        raise RuntimeError(f"No .png/.jpg file found in DMService. Sample items: {items[:3]}")

    print(f"[DMService] Listed {len(filenames)} files | Selected: {fname}")

    data = requests.get(
        f"{DM_URL}/api/DownloadFile",
        params={"fileName": fname},
        timeout=15,
    ).content
    doc_id, _ = submit_document(fname, data)
    return doc_id, fname, data


def process_queue_once(simulate_ocr_down: bool = False) -> None:
    remaining = []
    for doc_id in queue:
        rec = raw_db[doc_id]
        try:
            if simulate_ocr_down:
                raise ConnectionError("Simulated OCR outage (503 Service Unavailable)")

            # Service 2: OCR Service (Call 3 — sync Multipart MIME)
            ocr_resp = requests.post(
                f"{OCR_URL}/api/ProcessFile",
                params={"ocrLib": OCR_LIB},
                headers={"Accept": "application/json"},
                files={"file": (rec["filename"], rec["bytes"])},
                timeout=30,
            )
            ocr_resp.raise_for_status()
            print("[OCRService] Raw response preview:", repr(ocr_resp.text[:300]))
            extracted_text = extract_ocr_text(ocr_resp)

            # Service 3: Parser Service (Call 4 — Multipart MIME .txt)
            parse_resp = requests.post(
                f"{PARSER_URL}/api/ReadForm",
                headers={"Accept": "application/json"},
                files={"file": ("ocr.txt", extracted_text.encode("utf-8"), "text/plain")},
                timeout=30,
            )
            parse_resp.raise_for_status()

            # Save normalized output (idempotent by doc_id -> 0 duplicates)
            applicant_db[doc_id] = parse_resp.json()
            rec["status"] = "PROCESSED"
            rec["last_error"] = None

        except Exception as err:
            rec["last_error"] = str(err)
            outage = isinstance(err, (ConnectionError, requests.ConnectionError, requests.Timeout)) or (
                isinstance(err, requests.HTTPError) and err.response is not None and err.response.status_code >= 500
            )
            if outage:
                remaining.append(doc_id)  # Service unavailable: stay queued without using a retry
                continue
            rec["attempts"] += 1
            if rec["attempts"] >= MAX_RETRIES:
                rec["status"] = "NEEDS_HR_REVIEW"
            else:
                rec["status"] = "WAITING_FOR_OCR"
                remaining.append(doc_id)  # Stays queued for retry once OCR recovers
    queue[:] = remaining


if __name__ == "__main__":
    NUM_SUBMISSIONS = 5
    OUTAGE_PASSES = 3

    def counts() -> dict:
        c = {"WAITING_FOR_OCR": 0, "PROCESSED": 0, "NEEDS_HR_REVIEW": 0}
        for rec in raw_db.values():
            c[rec["status"]] = c.get(rec["status"], 0) + 1
        return c

    print("=== Intake: submitting scans ===")
    doc_ids, submitted_names = [], set()
    for _ in range(NUM_SUBMISSIONS):
        doc_id, fname, img_bytes = ingest_one_from_dm(exclude=submitted_names)
        submitted_names.add(fname)
        doc_ids.append(doc_id)
    _, dup = submit_document(raw_db[doc_ids[0]]["filename"], raw_db[doc_ids[0]]["bytes"])
    print(f"  Submitted {len(doc_ids)} scans | resubmitted 1 duplicate -> detected={dup}")

    print(f"\n=== OCR outage: {OUTAGE_PASSES} processing passes ===")
    for i in range(1, OUTAGE_PASSES + 1):
        process_queue_once(simulate_ocr_down=True)
        print(f"  Pass {i}: {counts()} | queue={len(queue)}")
    saved_during_outage = sum(1 for d in doc_ids if d in raw_db)

    print("\n=== OCR recovered: 1 processing pass ===")
    t0 = time.perf_counter()
    process_queue_once(simulate_ocr_down=False)
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    c = counts()
    print(f"  {c} | queue={len(queue)} | {elapsed_ms} ms")

    total = len(doc_ids)
    done = c["PROCESSED"] + c["NEEDS_HR_REVIEW"]
    dupes = (len(raw_db) - total) + (len(applicant_db) - c["PROCESSED"])
    print("\n=== Measured results ===")
    for name, target, actual, ok in [
        ("Saved to Raw DB during outage", "100%", f"{saved_during_outage}/{total}", saved_during_outage == total),
        ("Processed or flagged for HR after recovery", "100%",
         f"{done}/{total} ({c['PROCESSED']} processed, {c['NEEDS_HR_REVIEW']} HR)", done == total),
        ("Duplicate records", "0", str(dupes), dupes == 0),
    ]:
        print(f"  {'PASS' if ok else 'FAIL'} | {name}: target {target}, actual {actual}")
    print(f"  Recovery pass time: {elapsed_ms} ms")
    for d in doc_ids:
        if raw_db[d]["status"] != "PROCESSED":
            print(f"  {raw_db[d]['filename']}: {raw_db[d]['status']} ({raw_db[d]['last_error']})")
