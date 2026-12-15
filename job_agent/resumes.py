"""Keep the uploaded file and the inspected text together, separate from editable CVs."""

import hashlib
import io
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

import pdfplumber
from backend.accounts.auth import require_owner
from backend.accounts.owned import get_owned_or_404
from backend.api.routes_resumes import PDF_MAX_BYTES
from backend.models.db import Resume, get_db, utcnow
from fastapi import APIRouter, Depends, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from .models import ResumeVersion

router = APIRouter(prefix="/resumes")
owner = [Depends(require_owner)]


class Version(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    resume_id: UUID
    role: str
    language: str
    sha256: str
    status: Literal["pending", "approved", "revoked"]
    created_at: datetime
    approved_at: datetime | None
    revoked_at: datetime | None


class Details(Version):
    facts: dict[str, str]


def read_pdf(file: UploadFile) -> tuple[bytes, str]:
    data = file.file.read(PDF_MAX_BYTES + 1)
    if len(data) > PDF_MAX_BYTES:
        raise HTTPException(413, "PDF exceeds 10 MiB")
    if file.content_type != "application/pdf" or not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(415, "Expected a PDF upload")
    if not data.startswith(b"%PDF-"):
        raise HTTPException(422, "Invalid PDF signature")
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            text = "\n".join(page.extract_text() or "" for page in pdf.pages).strip()
    except Exception:
        raise HTTPException(422, "Unreadable or encrypted PDF") from None
    if len(text) < 50 or "\x00" in text:
        raise HTTPException(422, "Insufficient readable text for review")
    return data, text


def checked_bytes(version: ResumeVersion):
    if hashlib.sha256(version.original).hexdigest() != version.sha256:
        raise HTTPException(409, "Original PDF failed integrity check")
    return version.original


@router.post("", status_code=201, dependencies=owner)
def upload(
    file: UploadFile,
    role: Annotated[str, Form(min_length=1, max_length=120, pattern=r"\S")],
    language: Annotated[Literal["en", "ru"], Form()],
    db: Session = Depends(get_db),
) -> Details:
    data, text = read_pdf(file)
    # Local extraction only. The owner can inspect this verbatim text before approval.
    facts = {"summary": text}
    resume = Resume(name=role.strip(), json_data=facts, is_base=True)
    db.add(resume)
    db.flush()
    version = ResumeVersion(
        resume_id=resume.id,
        language=language,
        role=resume.name,
        original=data,
        sha256=hashlib.sha256(data).hexdigest(),
        facts=facts,
    )
    db.add(version)
    db.commit()
    return Details.model_validate(version)


@router.get("")
def list_versions(db: Session = Depends(get_db)) -> list[Version]:
    return db.query(ResumeVersion).order_by(ResumeVersion.created_at.desc()).all()


@router.get("/{version_id}")
def detail(version_id: UUID, db: Session = Depends(get_db)) -> Details:
    return get_owned_or_404(db, ResumeVersion, version_id)


@router.get(
    "/{version_id}/original",
    responses={200: {"content": {"application/pdf": {}}}},
    response_class=Response,
)
def original(version_id: UUID, db: Session = Depends(get_db)):
    version = get_owned_or_404(db, ResumeVersion, version_id)
    return Response(
        checked_bytes(version),
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="resume.pdf"'},
    )


def lock_version(db, version_id):
    version = db.query(ResumeVersion).filter_by(id=version_id).with_for_update().one_or_none()
    if version is None:
        raise HTTPException(404, "Resume version not found")
    return version


@router.post("/{version_id}/approve", dependencies=owner)
def approve(version_id: UUID, db: Session = Depends(get_db)) -> Version:
    version = lock_version(db, version_id)
    if version.revoked_at:
        raise HTTPException(409, "Revoked versions cannot be approved again")
    checked_bytes(version)
    if get_owned_or_404(db, Resume, version.resume_id).json_data != version.facts:
        raise HTTPException(409, "The base resume has changed since import")
    if not version.approved_at:
        version.approved_at = utcnow()
        db.commit()
    return Version.model_validate(version)


@router.post("/{version_id}/revoke", dependencies=owner)
def revoke(version_id: UUID, db: Session = Depends(get_db)) -> Version:
    version = lock_version(db, version_id)
    if not version.revoked_at:
        version.revoked_at = utcnow()
        db.commit()
    return Version.model_validate(version)
