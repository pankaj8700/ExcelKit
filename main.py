import json
import io
import uuid
import time
import threading
import os
from typing import List
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, UploadFile, File, HTTPException, Form
from fastapi.responses import Response, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger
import pandas as pd

load_dotenv()

BASE_DIR = Path(__file__).parent

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

MAX_FILE_SIZE = int(os.getenv("MAX_FILE_SIZE_MB", "200")) * 1024 * 1024
TEMP_FILE_TTL = int(os.getenv("TEMP_FILE_TTL_HOURS", "1")) * 3600

logger.info(f"Max file size: {MAX_FILE_SIZE // (1024*1024)}MB | Temp TTL: {TEMP_FILE_TTL // 3600}h")

MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB

async def validate_file_size(file: UploadFile) -> bytes:
    contents = await file.read()
    if len(contents) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="File too large. Maximum size is 10MB.")
    return contents

TEMP_DIR = BASE_DIR / "temp_uploads"
TEMP_DIR.mkdir(exist_ok=True)

# Auto-cleanup: delete temp files older than 1 hour
def cleanup_temp_files():
    while True:
        time.sleep(300)
        cutoff = time.time() - TEMP_FILE_TTL
        for f in TEMP_DIR.iterdir():
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
                logger.info(f"Cleaned up expired temp file: {f.name}")

threading.Thread(target=cleanup_temp_files, daemon=True).start()


@app.get("/", response_class=HTMLResponse)
async def index():
    html_file = BASE_DIR / "templates" / "index.html"
    return HTMLResponse(content=html_file.read_text(encoding="utf-8"))


@app.post('/json_to_xlsx/')
async def json_to_xlsx(file: UploadFile = File(...)):
    """Upload a JSON file, get XLSX download"""
    logger.info(f"Received JSON file: {file.filename}")
    try:
        if not file.filename.lower().endswith('.json'):
            raise HTTPException(status_code=400, detail="Only .json files are supported")

        contents = await validate_file_size(file)
        data = json.loads(contents)

        output = io.BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            # if JSON is a dict of sheets: {"Sheet1": [...], "Sheet2": [...]}
            if isinstance(data, dict) and all(isinstance(v, list) for v in data.values()):
                for sheet_name, rows in data.items():
                    pd.DataFrame(rows).to_excel(writer, sheet_name=sheet_name, index=False)
            # if JSON is a flat list: [{...}, {...}]
            elif isinstance(data, list):
                pd.DataFrame(data).to_excel(writer, sheet_name="Sheet1", index=False)
            else:
                raise HTTPException(status_code=400, detail="JSON must be a list or a dict of lists")

        output_filename = file.filename.rsplit('.', 1)[0] + '.xlsx'
        logger.info(f"Converted to {output_filename}")

        return Response(
            content=output.getvalue(),
            media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={"Content-Disposition": f"attachment; filename={output_filename}"}
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.post('/get_sheets/')
async def get_sheets(file: UploadFile = File(...)):
    """Upload file once — returns file_id and available sheet names"""
    logger.info(f"Received file: {file.filename}")
    try:
        contents = await validate_file_size(file)
        filename = file.filename.lower()

        if filename.endswith('.xlsx'):
            xl = pd.ExcelFile(io.BytesIO(contents))
            sheet_names = xl.sheet_names
        elif filename.endswith('.csv'):
            sheet_names = ["default"]
        else:
            raise HTTPException(status_code=400, detail="Only .csv and .xlsx files are supported")

        file_id = str(uuid.uuid4())
        save_path = TEMP_DIR / f"{file_id}_{file.filename}"
        save_path.write_bytes(contents)

        logger.info(f"Saved temp file with id: {file_id}, sheets: {sheet_names}")
        return {"file_id": file_id, "filename": file.filename, "sheets": sheet_names}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@app.post('/convert/')
async def convert(
    file_id: str = Form(..., description="file_id received from /get_sheets/"),
    selected_sheets: List[str] = Form(..., description="Sheet names to convert")
):
    """Send file_id + selected sheet names — downloads JSON (no re-upload)"""
    logger.info(f"Converting file_id: {file_id}, sheets: {selected_sheets}")
    try:
        matches = list(TEMP_DIR.glob(f"{file_id}_*"))
        if not matches:
            raise HTTPException(status_code=404, detail="File not found or already deleted")

        temp_file = matches[0]
        original_name = temp_file.name[len(file_id) + 1:]
        contents = temp_file.read_bytes()

        if original_name.lower().endswith('.csv'):
            df = pd.read_csv(io.StringIO(contents.decode('utf-8')))
            data = {"default": df.to_dict(orient='records')}

        elif original_name.lower().endswith('.xlsx'):
            all_sheets = pd.read_excel(io.BytesIO(contents), sheet_name=None)
            invalid = [s for s in selected_sheets if s not in all_sheets]
            if invalid:
                raise HTTPException(
                    status_code=400,
                    detail=f"Sheets not found: {invalid}. Available: {list(all_sheets.keys())}"
                )
            data = {s: all_sheets[s].to_dict(orient='records') for s in selected_sheets}

        # Delete temp file after conversion
        temp_file.unlink()
        logger.info(f"Converted and cleaned up: {temp_file.name}")

        json_bytes = json.dumps(data, indent=2).encode('utf-8')
        output_filename = original_name.rsplit('.', 1)[0] + '.json'

        return Response(
            content=json_bytes,
            media_type='application/json',
            headers={"Content-Disposition": f"attachment; filename={output_filename}"}
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
