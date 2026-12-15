from backend.accounts.auth import require_owner
from backend.accounts.context import current_account
from backend.models.db import Account, get_db
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from .config import Criteria, Profile, ProfileInput
from .models import SearchProfile

router = APIRouter()


def current_profile(db: Session):
    row = db.query(SearchProfile).order_by(SearchProfile.version.desc()).first()
    if row is None:
        return 0, Criteria()
    return row.version, Criteria.model_validate(row.criteria)


@router.get("/profile")
def get_profile(request: Request, db: Session = Depends(get_db)) -> Profile:
    version, criteria = current_profile(db)
    return Profile(**criteria.model_dump(), version=version, mode=request.app.state.runtime.mode)


@router.put("/profile", dependencies=[Depends(require_owner)])
def replace_profile(body: ProfileInput, request: Request, db: Session = Depends(get_db)) -> Profile:
    mode = request.app.state.runtime.mode
    if body.report.delivery_enabled and (
        mode == "demo" or not request.app.state.connections.can_send
    ):
        raise HTTPException(422, "Mail delivery requires dry_run and configured owner SMTP")
    if body.mode is not None and body.mode != mode:
        raise HTTPException(422, "The deployment controls the operating mode")
    # Serialize even two simultaneous first writes, before there is a profile to lock.
    db.query(Account).filter_by(id=current_account.get()).with_for_update().one()
    version, previous = current_profile(db)
    if body.version is not None and version != body.version:
        raise HTTPException(409, "Profile changed. Reload it before editing.")
    values = body.model_dump(exclude={"version", "mode"})
    if not version or values != previous.model_dump():
        version += 1
        db.add(SearchProfile(version=version, criteria=values))
        db.commit()
    return Profile(**values, version=version, mode=mode)
