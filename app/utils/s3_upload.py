import re
import os
import boto3
import logging
from uuid import uuid4
from fastapi import HTTPException
from botocore.exceptions import ClientError
from datetime import datetime, timezone
from sqlalchemy.orm import Session
from app.models.client_profiles import ClientProfile
from app.models.users import User
from app.models.file_uploads import FileUpload
from app.config import settings

logger = logging.getLogger(__name__)

s3_client = boto3.client(
    "s3",
    region_name=settings.AWS_REGION_S3,
    aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
    aws_secret_access_key=settings.AWS_SECRET
)

def gsa_upload(file,filename,type):
    try:
        file.file.seek(0) 
        if type == "gsa_upload":
            s3_key = f"master_uploads/{filename}"
        elif type == "cpl_upload":
            s3_key = f"cpl_pricelist_uploads/{filename}"
        elif type == "logo_upload":
            s3_key = f"company_logos/{filename}"

        s3_client.upload_fileobj(
            file.file,
            settings.S3_BUCKET_NAME,
            s3_key,
            ExtraArgs={"ContentType": file.content_type},
        )

        s3_url = f"https://{settings.S3_BUCKET_NAME}.s3.{settings.AWS_REGION_S3}.amazonaws.com/{s3_key}"

        return {
        "s3_key": s3_key,
        "url": s3_url,
        "size": file.size,
    }
    except ClientError as e:
        raise HTTPException(status_code=500, detail=f"S3 client error: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"An unexpected error occurred: {str(e)}")
def upload_export(file_obj, filename, content_type):
    """
    Uploads an export file to S3.
    """
    try:
        s3_key = f"exports/{filename}"
        s3_client.upload_fileobj(
            file_obj,
            settings.S3_BUCKET_NAME,
            s3_key,
            ExtraArgs={"ContentType": content_type},
        )
        return s3_key
    except Exception as e:
        logger.error(f"Error uploading export to S3: {e}")
        return None


def generate_presigned_url(s3_key: str, filename: str = None, expiration: int = 3600):
    """Generate a pre-signed URL to share an S3 object with forced download filename."""
    try:
        params = {"Bucket": settings.S3_BUCKET_NAME, "Key": s3_key}
        if filename:
            # Force browser to download with specific filename
            params["ResponseContentDisposition"] = f'attachment; filename="{filename}"'

        response = s3_client.generate_presigned_url(
            "get_object",
            Params=params,
            ExpiresIn=expiration,
        )
    except ClientError as e:
        logger.error(f"Error generating presigned URL: {e}")
        return None

    return response



def clean(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", value.strip())


def save_uploaded_file(db: Session, client_id: int, file, user_email: str, type, job_id: int = None):
    client = db.query(ClientProfile).filter_by(client_id=client_id).first()
    user = db.query(User).filter_by(email=user_email).first()

    base, ext = os.path.splitext(file.filename)
    unique_id = uuid4().hex[:8]
    clean_base = clean(base)

    if client:
        clean_client = "".join(c if c.isalnum() else "_" for c in client.company_name)
    else:
        clean_client = f"client_{client_id}"

    if type == "gsa_upload":
        filename = f"{clean_client}_master_{unique_id}_{clean_base}{ext}"
    elif type == "logo_upload":
        filename = f"{clean_client}_logo_{unique_id}_{clean_base}{ext}"
    elif type == "cpl_upload" and job_id:
        filename = f"{clean_client}_job_{job_id}_{unique_id}_{clean_base}{ext}"
    else:
        prefix = f"job_{job_id}" if job_id else type
        filename = f"{clean_client}_{prefix}_{unique_id}_{clean_base}{ext}"


    result = gsa_upload(file, filename, type)

    db.add(
        FileUpload(
            user_id=user.user_id,
            uploaded_by=user.user_id,
            client_id=client_id,
            job_id=job_id,
            original_filename=file.filename,
            s3_saved_filename=filename,
            notes=type,
            s3_saved_path=result["url"],
            file_size=result["size"],
        )
    )

    db.commit()
    return result
 