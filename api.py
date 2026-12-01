import os
import uuid

from flask import Flask, jsonify, request, send_from_directory

from vertical_slice_prototype import run_pipeline

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IMAGES_DIR = os.path.join(BASE_DIR, "images")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"  # first 8 bytes of every valid PNG

os.makedirs(IMAGES_DIR, exist_ok=True)


@app.route("/", methods=["GET"])
def index():
    # Serve the intake portal page from the same folder as app.py
    return send_from_directory(BASE_DIR, "index.html")


@app.after_request
def add_cors_headers(response):
    # Lets the HTML frontend (opened from a file or another origin) read responses
    response.headers["Access-Control-Allow-Origin"] = "*"
    return response


@app.route("/application_scan", methods=["POST"])
def application_scan():
    # Expect a multipart/form-data upload with a file field named "file"
    if "file" not in request.files:
        return jsonify(error="No file attached. Send a PNG as form field 'file'."), 400

    file = request.files["file"]
    if file.filename == "":
        return jsonify(error="No file selected."), 400

    # Verify the content is really a PNG (not just named .png)
    data = file.read()
    if not data.startswith(PNG_SIGNATURE):
        return jsonify(error="Invalid file. Only PNG images are accepted."), 400

    # Generate our own filename so client-supplied names can't cause path issues
    filename = f"{uuid.uuid4().hex}.png"
    with open(os.path.join(IMAGES_DIR, filename), "wb") as f:
        f.write(data)

    # Trigger the pipeline: pull scans from the DM service, run the simulated OCR
    # outage and recovery, and process the DM scans together with the uploaded image.
    try:
        result = run_pipeline(filename, data)
    except ValueError as err:
        return jsonify(error=str(err)), 400
    except Exception as err:
        return jsonify(error=f"Processing failed: {err}"), 500

    status = result["submitted"]["uploaded"]["status"]
    if status == "PROCESSED":
        message = "Image received and processed."
    elif status == "NEEDS_HR_REVIEW":
        message = "Image received but could not be processed; flagged for HR review."
    else:
        message = "Image received and saved; a processing service is unavailable, so it is queued for retry."

    return jsonify(
        message=message,
        filename=filename,
        status=status,
        result=result,
    ), (200 if result["submitted"]["uploaded"]["duplicate"] else 201)


if __name__ == "__main__":
    # Port 80 is the standard HTTP port; override with PORT env var if needed.
    port = int(os.environ.get("PORT", 80))
    app.run(host="0.0.0.0", port=port)
