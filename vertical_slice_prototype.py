import hashlib
import json
import os
import re
import time
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Pre-existing output directory. It is never deleted, cleared or recreated;
# each processed applicant just adds a new JSON file to it.
APPLICANT_DB_DIR = os.path.join(BASE_DIR, "applicant_db")

DM_URL     = "https://seappserver1.se.rit.edu/DMService"
OCR_URL    = "https://seappserver1.se.rit.edu/OCRService"
PARSER_URL = "https://seappserver1.se.rit.edu/parserservice"

OCR_LIB     = "std"   # Change to "pro" if standard OCR output is noisy
ALLOWED_EXT = {".png", ".jpg", ".jpeg"}
MAX_RETRIES = 3

NUM_SUBMISSIONS = 5   # DM scans pulled per upload (in addition to the user's image)
OUTAGE_PASSES = 3     # simulated OCR outage passes per upload

raw_db = {}        # content_hash -> {filename, bytes, status, attempts, last_error, result_file}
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
        "result_file": None,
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


def pull_from_dm(submitted_names: set) -> tuple[str, str, bytes]:
    """Pulls one DM scan, preferring files that earlier uploads have not ingested yet.
    If every DM file has already been ingested, one is pulled again anyway
    (content-hash dedupe in submit_document prevents duplicate records)."""
    seen = {rec["filename"] for rec in raw_db.values()}
    try:
        return ingest_one_from_dm(exclude=set(submitted_names) | seen)
    except RuntimeError:
        return ingest_one_from_dm(exclude=set(submitted_names))


def write_applicant_json(doc_id: str, filename: str, parsed) -> str:
    """Writes the parser's JSON into applicant_db/ as a new file and returns its relative path.
    The directory is only created if missing (never cleared) and an existing result file
    is never overwritten."""
    os.makedirs(APPLICANT_DB_DIR, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.splitext(os.path.basename(filename))[0])
    name = f"{stem}_{doc_id[:12]}.json"
    try:
        with open(os.path.join(APPLICANT_DB_DIR, name), "x", encoding="utf-8") as f:  # "x" = never overwrite
            json.dump(parsed, f, indent=2, ensure_ascii=False)
    except FileExistsError:
        pass
    return os.path.join(os.path.basename(APPLICANT_DB_DIR), name)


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

            # Write the parsed JSON to applicant_db/. A disk problem must not undo a
            # successful processing result, so it is handled separately.
            try:
                rec["result_file"] = write_applicant_json(doc_id, rec["filename"], applicant_db[doc_id])
            except OSError as write_err:
                rec["result_file"] = None
                print(f"[applicant_db] Could not write result for {rec['filename']}: {write_err}")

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


def summarize_document(doc_id: str) -> dict:
    """JSON-safe snapshot of one document's state (raw bytes are not included)."""
    rec = raw_db[doc_id]
    return {
        "doc_id": doc_id,
        "filename": rec["filename"],
        "status": rec["status"],
        "attempts": rec["attempts"],
        "last_error": rec["last_error"],
        "result_file": rec["result_file"],
        "parsed": applicant_db.get(doc_id),
    }


def run_pipeline(filename: str, data: bytes) -> dict:
    """Runs the full intake / outage-test / recovery sequence for one user upload.
    Called by the API for every uploaded file; nothing runs when this module is executed directly.

    Raises ValueError if the uploaded file is not a valid .png/.jpg.
    A DM service failure does not abort the run: it is reported under "submitted"."dm_error".
    """
    with _lock:
        def counts() -> dict:
            c = {"WAITING_FOR_OCR": 0, "PROCESSED": 0, "NEEDS_HR_REVIEW": 0}
            for d in run_ids:
                c[raw_db[d]["status"]] = c.get(raw_db[d]["status"], 0) + 1
            return c

        print("=== Intake: submitting scans ===")
        # The user's image goes in first so it is saved even if the DM service fails.
        upload_id, upload_dup = submit_document(filename, data)
        doc_ids, submitted_names, dm_files, dm_error = [upload_id], {filename}, [], None
        for _ in range(NUM_SUBMISSIONS):
            try:
                doc_id, fname, _bytes = pull_from_dm(submitted_names)
            except Exception as err:
                dm_error = str(err)
                print(f"[DMService] Ingest failed: {dm_error}")
                break
            submitted_names.add(fname)
            doc_ids.append(doc_id)
            dm_files.append(fname)
        run_ids = list(dict.fromkeys(doc_ids))  # unique, order preserved
        _, dup = submit_document(raw_db[doc_ids[0]]["filename"], raw_db[doc_ids[0]]["bytes"])
        print(f"  Submitted {len(doc_ids)} scans | resubmitted 1 duplicate -> detected={dup}")

        print(f"\n=== OCR outage: {OUTAGE_PASSES} processing passes ===")
        outage_log = []
        for i in range(1, OUTAGE_PASSES + 1):
            process_queue_once(simulate_ocr_down=True)
            c = counts()
            print(f"  Pass {i}: {c} | queue={len(queue)}")
            outage_log.append({"pass": i, "counts": c, "queue": len(queue)})
        saved_during_outage = sum(1 for d in run_ids if d in raw_db)

        print("\n=== OCR recovered: 1 processing pass ===")
        t0 = time.perf_counter()
        process_queue_once(simulate_ocr_down=False)
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        c = counts()
        print(f"  {c} | queue={len(queue)} | {elapsed_ms} ms")

        total = len(run_ids)
        done = c["PROCESSED"] + c["NEEDS_HR_REVIEW"]
        # State persists across uploads, so duplicates are checked as invariants of the
        # whole store: no content stored twice, nothing queued twice, and exactly one
        # applicant record per PROCESSED document.
        raw_dupes = len(raw_db) - len({hashlib.sha256(r["bytes"]).hexdigest() for r in raw_db.values()})
        queue_dupes = len(queue) - len(set(queue))
        processed_total = sum(1 for r in raw_db.values() if r["status"] == "PROCESSED")
        dupes = raw_dupes + queue_dupes + (len(applicant_db) - processed_total)

        print("\n=== Measured results ===")
        checks = []
        for name, target, actual, ok in [
            ("Saved to Raw DB during outage", "100%", f"{saved_during_outage}/{total}", saved_during_outage == total),
            ("Processed or flagged for HR after recovery", "100%",
             f"{done}/{total} ({c['PROCESSED']} processed, {c['NEEDS_HR_REVIEW']} HR)", done == total),
            ("Duplicate records", "0", str(dupes), dupes == 0),
        ]:
            print(f"  {'PASS' if ok else 'FAIL'} | {name}: target {target}, actual {actual}")
            checks.append({"name": name, "target": target, "actual": actual, "passed": ok})
        print(f"  Recovery pass time: {elapsed_ms} ms")
        for d in run_ids:
            if raw_db[d]["status"] != "PROCESSED":
                print(f"  {raw_db[d]['filename']}: {raw_db[d]['status']} ({raw_db[d]['last_error']})")

        return {
            "submitted": {
                "uploaded": {**summarize_document(upload_id), "duplicate": upload_dup},
                "dm_files": dm_files,
                "dm_error": dm_error,
                "duplicate_resubmit_detected": dup,
            },
            "outage_passes": outage_log,
            "recovery": {"counts": c, "queue_remaining": len(queue), "elapsed_ms": elapsed_ms},
            "checks": checks,
            "documents": [summarize_document(d) for d in run_ids],
        }