import asyncio
import logging
import shutil
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import laspy
from fastapi import BackgroundTasks, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from laspy.compression import LazBackend

from s3_upload import initialize_s3_uploads
from s3_upload import file_router as s3_file_router
from s3_upload import router as s3_upload_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup event
    initialize_s3_uploads()
    yield
    # Shutdown event
    
app = FastAPI(lifespan=lifespan)
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
logger.addHandler(logging.StreamHandler())

# Directories for storing
STORAGE_DIR = Path("storage")
TEMP_DIR = STORAGE_DIR / "tmp"
LAZ_DIR = STORAGE_DIR / "laz"

TEMP_DIR.mkdir(parents=True, exist_ok=True)
LAZ_DIR.mkdir(parents=True, exist_ok=True)
# Higher it is, more memory usage
# Lower it is, more disk read/writes
BUFFER_SIZE = 4*1024*1024

app.include_router(s3_upload_router)
app.include_router(s3_file_router)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

def delete_temp_files_older_than(directory: Path, max_age_seconds: int = 300) -> None:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=max_age_seconds)

    if not directory.exists():
        return

    for path in directory.iterdir():
        if not path.is_file():
            continue

        try:
            modified_time = datetime.fromtimestamp(
                path.stat().st_mtime,
                tz=timezone.utc,
            )

            if modified_time < cutoff:
                path.unlink()
                logger.info("Deleted old temp file: %s", path)

        except FileNotFoundError:
            # Another process may have deleted it already.
            continue
        except Exception:
            logger.exception("Failed to delete temp file: %s", path)

@app.get("/")
def read_root():
    return {"Hello": "World"}

@app.delete("/storage")
def clean_storage():
    delete_temp_files_older_than(TEMP_DIR, max_age_seconds=1)
    delete_temp_files_older_than(LAZ_DIR, max_age_seconds=1)
    return {"message": "Storage cleaned"}

def compress_las_to_laz(
    input_las_path: str, 
    output_laz_path: str,
    chunk_size: int = 1_000_000
) -> None:
    with laspy.open(input_las_path) as reader:
        with laspy.open(
            output_laz_path,
            mode="w",
            header=reader.header,
            do_compress=True,
            laz_backend=LazBackend.LazrsParallel,
        ) as writer:
            for points in reader.chunk_iterator(chunk_size):
                writer.write_points(points)
    
def decompress_laz_to_las(
    laz_path: Path, 
    las_path: Path,
    chunk_size: int = 1_000_000
) -> None:
    with laspy.open(laz_path) as reader:
        with laspy.open(
            las_path,
            mode="w",
            header=reader.header,
            do_compress=False
        ) as writer:
            for points in reader.chunk_iterator(chunk_size):
                writer.write_points(points)
                
def background_compress_job(dataset_id: str, las_path: Path, laz_path: Path):
    logger.info("Compression started dataset_id=%s input=%s", dataset_id, las_path)

    try:
        compress_las_to_laz(las_path, laz_path)

        las_path.unlink(missing_ok=True)

        logger.info("Compression finished dataset_id=%s output=%s", dataset_id, laz_path)

    except Exception:
        logger.exception("Compression failed dataset_id=%s", dataset_id)
        raise
    
@app.post("/point-clouds/background")
async def upload_point_cloud_background(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
):
    if not file.filename or not file.filename.lower().endswith(".las"):
        raise HTTPException(status_code=400, detail="Only .las files are accepted")

    dataset_id = str(uuid4())
    temp_las_path = TEMP_DIR / f"{dataset_id}.las"
    final_laz_path = LAZ_DIR / f"{dataset_id}.laz"

    with temp_las_path.open("wb") as destination_file:
        shutil.copyfileobj(file.file, destination_file, length=BUFFER_SIZE)

    await file.close()
    
    background_tasks.add_task(
        background_compress_job,
        dataset_id,
        temp_las_path,
        final_laz_path,
    )

    return {
        "id": dataset_id,
        "status": "compressing",
        "message": "Upload accepted. Compression is running in background.",
    }
    
@app.post("/point-cloud-upload")
async def upload_las(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".las"):
        raise HTTPException(
            status_code=400,
            detail="Only .las files are accepted for this endpoint.",
        )
    
    # For safety, generate uuid
    dataset_id = str(uuid4())
    
    temp_las_path = TEMP_DIR / f"{dataset_id}.las"
    final_laz_path = LAZ_DIR / f"{dataset_id}.laz"
    
    try:
        # Save to disk temprorarily
        with temp_las_path.open("wb") as destination_file:
            shutil.copyfileobj(file.file, destination_file, length=BUFFER_SIZE)
            
        # In production, it's best workers handle it
        compress_las_to_laz(temp_las_path, final_laz_path)
        
        temp_las_path.unlink(missing_ok=True)
        
        return {
            "id": dataset_id,
            "original_filename": file.filename,
            "stored_as": f"{dataset_id}.laz",
            "status": "ready",
        }
        
    except laspy.errors.LaspyException as e:
        temp_las_path.unlink(missing_ok=True)
        final_laz_path.unlink(missing_ok=True)

        raise HTTPException(
            status_code=400,
            detail=f"Invalid or unsupported LAS file: {str(e)}",
        )

    except Exception as e:
        temp_las_path.unlink(missing_ok=True)
        final_laz_path.unlink(missing_ok=True)

        raise HTTPException(
            status_code=500,
            detail=f"Failed to process file: {str(e)}",
        )

    finally:
        await file.close()
        
        
@app.get("/point-clouds/{dataset_id}/download-las")
async def download_as_las(dataset_id: str):
    laz_path = LAZ_DIR / f"{dataset_id}.laz"

    if not laz_path.exists():
        raise HTTPException(status_code=404, detail="Point cloud not found")

    temp_las_path = TEMP_DIR / f"{dataset_id}.las"

    try:
        if temp_las_path.exists():
            return FileResponse(
                path=temp_las_path,
                filename=f"{dataset_id}.las",
                # Octet-stream the binary file, tells the browser to download it.
                # It means it's generic binary file.
                media_type="application/octet-stream",
            )
             
        decompress_laz_to_las(laz_path, temp_las_path)

        return FileResponse(
            path=temp_las_path,
            filename=f"{dataset_id}.las",
            # Octet-stream the binary file, tells the browser to download it.
            media_type="application/octet-stream",
        )

    except Exception as e:
        temp_las_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=str(e))       
