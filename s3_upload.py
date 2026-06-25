import math
import os
from typing import Any
from uuid import uuid4

import boto3
from botocore.client import BaseClient, Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

""" BE FE Flow
File has 20 parts
Backend gives URLs for parts 1–10
Frontend uploads parts 1–10 to S3
Frontend stores ETags for parts 1–10
Frontend asks backend for URLs for parts 11–20
Frontend uploads parts 11–20
Frontend stores ETags for parts 11–20
Frontend calls complete API with all 20 part numbers + ETags
Backend calls S3 CompleteMultipartUpload
"""


MIN_PART_SIZE = 5 * 1024 * 1024
DEFAULT_PART_SIZE = 64 * 1024 * 1024
MAX_PARTS = 10_000
PRESIGNED_URL_EXPIRES_IN_SECONDS = 3600

# Register router endpoints
router = APIRouter(prefix="/s3/multipart", tags=["s3-multipart"])
file_router = APIRouter(prefix="/s3", tags=["s3-files"])

# .env variables
S3_BUCKET_NAME = os.getenv("S3_BUCKET_NAME", "demo-bucket")
AWS_REGION = os.getenv("AWS_DEFAULT_REGION", "ap-northeast-3")
S3_ENDPOINT_URL = os.getenv("S3_ENDPOINT_URL", "http://localstack:4566")
S3_PRESIGN_ENDPOINT_URL = os.getenv(
    "S3_PRESIGN_ENDPOINT_URL",
    "http://localhost:4566",
)

# Request model for starting a multipart upload
class StartMultipartUploadRequest(BaseModel):
    filename: str = Field(min_length=1)
    file_size_bytes: int = Field(gt=0)
    content_type: str | None = None

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, value: str) -> str:
        sanitized = sanitize_filename(value)
        if not sanitized.lower().endswith(".las"):
            raise ValueError("Only .las files are accepted")
        return value

# Response model for starting a multipart upload
class StartMultipartUploadResponse(BaseModel):
    dataset_id: str
    key: str
    upload_id: str
    part_size: int
    total_parts: int
    expires_in_seconds: int

# Request model for presigning parts
class PresignPartsRequest(BaseModel):
    key: str = Field(min_length=1)
    upload_id: str = Field(min_length=1)
    part_numbers: list[int] = Field(min_length=1)

    @field_validator("part_numbers")
    @classmethod
    def validate_part_numbers(cls, values: list[int]) -> list[int]:
        if len(values) != len(set[int](values)):
            raise ValueError("part_numbers must be unique")
        for value in values:
            if value < 1 or value > MAX_PARTS:
                raise ValueError(f"part_numbers must be between 1 and {MAX_PARTS}")
        return values


class PresignedPart(BaseModel):
    part_number: int
    url: str

# Response model for presigning parts
# Basically like pagination
class PresignPartsResponse(BaseModel):
    key: str
    upload_id: str
    parts: list[PresignedPart]


class CompletedPart(BaseModel):
    part_number: int = Field(ge=1, le=MAX_PARTS)
    etag: str = Field(min_length=1)

# Request model for completing a multipart upload
class CompleteMultipartUploadRequest(BaseModel):
    key: str = Field(min_length=1)
    upload_id: str = Field(min_length=1)
    parts: list[CompletedPart] = Field(min_length=1)

    @field_validator("parts")
    @classmethod
    def validate_parts(cls, values: list[CompletedPart]) -> list[CompletedPart]:
        part_numbers = [value.part_number for value in values]
        if len(part_numbers) != len(set(part_numbers)):
            raise ValueError("parts must contain unique part_number values")
        return values


# Response model for completing a multipart upload
class CompleteMultipartUploadResponse(BaseModel):
    dataset_id: str | None
    key: str
    bucket: str
    location: str | None
    etag: str | None
    status: str


# Request model for aborting a multipart upload
class AbortMultipartUploadRequest(BaseModel):
    key: str = Field(min_length=1)
    upload_id: str = Field(min_length=1)


# Response model for aborting a multipart upload
class AbortMultipartUploadResponse(BaseModel):
    key: str
    upload_id: str
    status: str

# Response model for presigned LAZ download URL
class PresignedLazDownloadResponse(BaseModel):
    bucket: str
    key: str
    download_url: str
    expires_in_seconds: int


def calculate_s3_part_size(file_size_bytes: int) -> int:
    needed_part_size = math.ceil(file_size_bytes / MAX_PARTS)
    part_size = max(DEFAULT_PART_SIZE, needed_part_size, MIN_PART_SIZE)

    mib = 1024 * 1024
    part_size = math.ceil(part_size / mib) * mib

    return part_size


def sanitize_filename(filename: str) -> str:
    sanitized = filename.replace("\\", "/").split("/")[-1].strip()
    if not sanitized:
        raise ValueError("filename must not be empty")
    return sanitized


def build_object_key(dataset_id: str, filename: str) -> str:
    return f"point-clouds/{dataset_id}/{sanitize_filename(filename)}"


def extract_dataset_id_from_key(key: str) -> str | None:
    parts = key.split("/")
    if len(parts) >= 3 and parts[0] == "point-clouds":
        return parts[1]
    return None


def get_s3_config() -> Config:
    return Config(
        signature_version="s3v4",
        s3={"addressing_style": "path"},
    )


def get_s3_client(endpoint_url: str) -> BaseClient:
    return boto3.client(
        "s3",
        region_name=AWS_REGION,
        endpoint_url=endpoint_url,
        config=get_s3_config(),
    )


def get_operational_s3_client() -> BaseClient:
    return get_s3_client(S3_ENDPOINT_URL)


def get_presign_s3_client() -> BaseClient:
    return get_s3_client(S3_PRESIGN_ENDPOINT_URL)


def ensure_bucket_exists() -> None:
    s3_client = get_operational_s3_client()
    try:
        s3_client.head_bucket(Bucket=S3_BUCKET_NAME)
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code")
        if error_code not in {"404", "NoSuchBucket"}:
            raise

        create_kwargs: dict[str, Any] = {"Bucket": S3_BUCKET_NAME}
        if AWS_REGION != "us-east-1":
            create_kwargs["CreateBucketConfiguration"] = {
                "LocationConstraint": AWS_REGION
            }

        try:
            s3_client.create_bucket(**create_kwargs)
        except ClientError as create_exc:
            create_error_code = create_exc.response.get("Error", {}).get("Code")
            if create_error_code not in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
                raise


def ensure_bucket_cors() -> None:
    s3_client = get_operational_s3_client()
    s3_client.put_bucket_cors(
        Bucket=S3_BUCKET_NAME,
        CORSConfiguration={
            "CORSRules": [
                {
                    "AllowedOrigins": ["*"],
                    "AllowedMethods": ["PUT", "GET", "HEAD"],
                    "AllowedHeaders": ["*"],
                    "ExposeHeaders": ["ETag"],
                    "MaxAgeSeconds": 3000,
                }
            ]
        },
    )


def initialize_s3_uploads() -> None:
    try:
        ensure_bucket_exists()
        ensure_bucket_cors()
    except (BotoCoreError, ClientError) as exc:
        raise RuntimeError("Failed to initialize S3 bucket for multipart uploads") from exc


def map_s3_error(exc: Exception, action: str) -> HTTPException:
    if isinstance(exc, ClientError):
        error_code = exc.response.get("Error", {}).get("Code", "Unknown")
        detail = f"S3 {action} failed: {error_code}"
    else:
        detail = f"S3 {action} failed"
    return HTTPException(status_code=500, detail=detail)


def validate_laz_key(key: str) -> str:
    normalized_key = key.strip()
    if not normalized_key:
        raise HTTPException(status_code=400, detail="key is required")
    if not normalized_key.lower().endswith(".laz"):
        raise HTTPException(status_code=400, detail="Only .laz objects are supported")
    return normalized_key

# streaming_body is response["Body"]
# It stores the chunks in the memory, 1mb at a time.
def stream_s3_body(streaming_body: Any, chunk_size: int = 1024 * 1024):
    try:
        for chunk in streaming_body.iter_chunks(chunk_size=chunk_size):
            if chunk:
                yield chunk
    finally:
        streaming_body.close()


def ensure_s3_object_exists(key: str) -> None:
    try:
        # head_object is metadata check. Used to check if object exists.
        get_operational_s3_client().head_object(
            Bucket=S3_BUCKET_NAME,
            Key=key,
        )
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code")
        if error_code in {"404", "NoSuchKey"}:
            raise HTTPException(status_code=404, detail="S3 object not found") from exc
        raise map_s3_error(exc, "check S3 object") from exc
    except BotoCoreError as exc:
        raise map_s3_error(exc, "check S3 object") from exc


@router.post("/start", response_model=StartMultipartUploadResponse)
async def start_multipart_upload(
    request: StartMultipartUploadRequest,
) -> StartMultipartUploadResponse:
    dataset_id = str(uuid4())
    key = build_object_key(dataset_id, request.filename)
    part_size = calculate_s3_part_size(request.file_size_bytes)
    total_parts = math.ceil(request.file_size_bytes / part_size)

    create_kwargs: dict[str, Any] = {
        "Bucket": S3_BUCKET_NAME,
        "Key": key,
    }
    if request.content_type:
        create_kwargs["ContentType"] = request.content_type

    try:
        response = get_operational_s3_client().create_multipart_upload(**create_kwargs)
    except (BotoCoreError, ClientError) as exc:
        raise map_s3_error(exc, "create multipart upload") from exc

    upload_id = response.get("UploadId")
    if not upload_id:
        raise HTTPException(status_code=500, detail="S3 create multipart upload failed")

    return StartMultipartUploadResponse(
        dataset_id=dataset_id,
        key=key,
        upload_id=upload_id,
        part_size=part_size,
        total_parts=total_parts,
        expires_in_seconds=PRESIGNED_URL_EXPIRES_IN_SECONDS,
    )


@router.post("/presign-parts", response_model=PresignPartsResponse)
async def presign_parts(request: PresignPartsRequest) -> PresignPartsResponse:
    s3_client = get_presign_s3_client()

    try:
        parts = [
            PresignedPart(
                part_number=part_number,
                url=s3_client.generate_presigned_url(
                    "upload_part",
                    Params={
                        "Bucket": S3_BUCKET_NAME,
                        "Key": request.key,
                        "UploadId": request.upload_id,
                        "PartNumber": part_number,
                    },
                    ExpiresIn=PRESIGNED_URL_EXPIRES_IN_SECONDS,
                    HttpMethod="PUT",
                ),
            )
            for part_number in request.part_numbers
        ]
    except (BotoCoreError, ClientError) as exc:
        raise map_s3_error(exc, "presign part URLs") from exc

    return PresignPartsResponse(
        key=request.key,
        upload_id=request.upload_id,
        parts=parts,
    )


@router.post("/complete", response_model=CompleteMultipartUploadResponse)
async def complete_multipart_upload(
    request: CompleteMultipartUploadRequest,
) -> CompleteMultipartUploadResponse:
    sorted_parts = sorted(request.parts, key=lambda part: part.part_number)
    multipart_upload = {
        "Parts": [
            {"PartNumber": part.part_number, "ETag": part.etag}
            for part in sorted_parts
        ]
    }

    try:
        response = get_operational_s3_client().complete_multipart_upload(
            Bucket=S3_BUCKET_NAME,
            Key=request.key,
            UploadId=request.upload_id,
            MultipartUpload=multipart_upload,
        )
    except (BotoCoreError, ClientError) as exc:
        raise map_s3_error(exc, "complete multipart upload") from exc

    return CompleteMultipartUploadResponse(
        dataset_id=extract_dataset_id_from_key(request.key),
        key=request.key,
        bucket=response.get("Bucket", S3_BUCKET_NAME),
        location=response.get("Location"),
        etag=response.get("ETag"),
        status="completed",
    )


@router.post("/abort", response_model=AbortMultipartUploadResponse)
async def abort_multipart_upload(
    request: AbortMultipartUploadRequest,
) -> AbortMultipartUploadResponse:
    try:
        get_operational_s3_client().abort_multipart_upload(
            Bucket=S3_BUCKET_NAME,
            Key=request.key,
            UploadId=request.upload_id,
        )
    except (BotoCoreError, ClientError) as exc:
        raise map_s3_error(exc, "abort multipart upload") from exc

    return AbortMultipartUploadResponse(
        key=request.key,
        upload_id=request.upload_id,
        status="aborted",
    )


# Stream LAZ file directly from BE
# {key} is the dataset_id/filename.laz like point-clouds/<dataset_id>/<filename>
@file_router.get("/laz/download")
async def download_laz_file(
    key: str = Query(..., min_length=1),
):
    normalized_key = validate_laz_key(key)

    try:
        # S3 Streaming body
        # response["Body"] is streaming object
        response = get_operational_s3_client().get_object(
            Bucket=S3_BUCKET_NAME,
            Key=normalized_key,
        )
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code")
        if error_code in {"404", "NoSuchKey"}:
            raise HTTPException(status_code=404, detail="LAZ object not found") from exc
        raise map_s3_error(exc, "download LAZ object") from exc
    except BotoCoreError as exc:
        raise map_s3_error(exc, "download LAZ object") from exc

    filename = sanitize_filename(normalized_key)
    # Content-Disposition is HTTP response header that tells the client how to treat the returned file.
    # Without it, the client still gets the bytes, but may not know the intended download filename or handling.
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
    }

    content_length = response.get("ContentLength")
    if content_length is not None:
        headers["Content-Length"] = str(content_length)

    etag = response.get("ETag")
    if etag:
        headers["ETag"] = etag
        
    # Read the streaming body chunks and stream.
    return StreamingResponse(
        stream_s3_body(response["Body"]),
        media_type=response.get("ContentType") or "application/octet-stream",
        headers=headers,
    )


# Presign LAZ download URL
# {key} is the dataset_id/filename.laz like point-clouds/<dataset_id>/<filename>
@file_router.get("/laz/presign-download", response_model=PresignedLazDownloadResponse)
async def presign_laz_download(
    key: str = Query(..., min_length=1),
):
    normalized_key = validate_laz_key(key)
    ensure_s3_object_exists(normalized_key)

    try:
        download_url = get_presign_s3_client().generate_presigned_url(
            "get_object",
            Params={
                "Bucket": S3_BUCKET_NAME,
                "Key": normalized_key,
            },
            ExpiresIn=PRESIGNED_URL_EXPIRES_IN_SECONDS,
            HttpMethod="GET",
        )
    except (BotoCoreError, ClientError) as exc:
        raise map_s3_error(exc, "presign LAZ download URL") from exc

    return PresignedLazDownloadResponse(
        bucket=S3_BUCKET_NAME,
        key=normalized_key,
        download_url=download_url,
        expires_in_seconds=PRESIGNED_URL_EXPIRES_IN_SECONDS,
    )
