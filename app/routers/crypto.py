from fastapi import APIRouter, Depends

from ..dependencies import get_current_user
from ..services.block_crypto import SUPPORTED_FORMATS
from ..services.crypto_format import v2_from, write_format_for

router = APIRouter(prefix="/api/v1")


@router.get("/crypto")
def crypto_status(current_user=Depends(get_current_user)):
    """The block format clients should write now, and what the server reads.

    See services/crypto_format.py for when format 2 switches on.
    """
    return {
        "read_formats": list(SUPPORTED_FORMATS),
        "write_format": write_format_for(current_user),
        "legacy_client_seen_at": current_user.get("legacy_client_seen_at"),
        "v2_from": v2_from(current_user),
    }
