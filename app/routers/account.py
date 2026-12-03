"""Password reset by e-mail, the wrapped master key, and key transfer.

See services/account_keys.py for how the pieces fit. In short:

1. POST /password/forgot mails a one-time code; POST /password/reset sets a
   new password with it. That gives the account back, not the master key:
   the server never has it.
2. The new device then gets the key from a device that is still signed in
   (/key-transfer), or from the user's recovery code (GET /key).
3. If neither is possible, /key/reset-vault empties the account so it can
   start over with a key derived from the new password.

A reset does not sign the other devices out: they hold the master key, and
the transfer needs one of them.
"""
import logging
import os
import secrets
import shutil

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from passlib.context import CryptContext

from .. import crud
from ..config import STORAGE_DIR
from ..database import get_db
from ..dependencies import get_current_user, invalidate_cached_user
from ..limiter import limiter
from ..models import (ForgotPasswordRequest, KeyTransferAnswer, KeyTransferRequest,
                      ResetPasswordRequest, WrappedKeyRequest)
from ..services import account_keys as ak
from ..services import mailer

logger = logging.getLogger("VaultSync")
router = APIRouter(prefix="/api/v1/auth")
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

_RESET_FAILED = "Invalid or expired code"


def _reset_mail(code: str) -> str:
    minutes = ak.RESET_CODE_TTL_S // 60
    return (
        "Someone asked to reset the password of your VaultSync account.\n\n"
        f"Your code: {code}\n\n"
        f"Type it in the app within {minutes} minutes. If it wasn't you, ignore this "
        "e-mail: your password stays as it is.\n\n"
        "---\n\n"
        "Alguien ha pedido restablecer la contraseña de tu cuenta de VaultSync.\n\n"
        f"Tu código: {code}\n\n"
        f"Escríbelo en la app en los próximos {minutes} minutos. Si no has sido tú, "
        "ignora este correo: tu contraseña no cambia.\n"
    )


_CHANGED_MAIL = (
    "The password of your VaultSync account was just reset with a code sent to "
    "this address. If it wasn't you, reset it again now and check your devices.\n\n"
    "---\n\n"
    "Se acaba de restablecer la contraseña de tu cuenta de VaultSync con un código "
    "enviado a esta dirección. Si no has sido tú, restablécela otra vez ahora y "
    "revisa tus dispositivos.\n"
)


# --- Password reset by e-mail ---

@router.post("/password/forgot")
@limiter.limit("3/minute")
@limiter.limit("10/hour")
def forgot_password(request: Request, body: ForgotPasswordRequest, background: BackgroundTasks):
    """Mails a reset code. Answers the same whether or not the e-mail has an account."""
    if not mailer.is_configured():
        raise HTTPException(status_code=503, detail="Password reset by e-mail is not set up on this server")

    with get_db() as conn:
        user = crud.get_user_by_email(conn, body.email)
        if user:
            code = ak.new_reset_code()
            crud.create_password_reset(conn, user["id"], ak.hash_reset_code(code),
                                       ak.now_s() + ak.RESET_CODE_TTL_S)
            conn.commit()
            # After the response, so its timing doesn't tell whether the
            # account exists.
            background.add_task(mailer.send_mail_logged, user["email"],
                                "VaultSync password reset", _reset_mail(code))
            logger.info(f"🔑 RESET: code issued for user {user['id']}")
    return {"status": "sent"}


@router.post("/password/reset")
@limiter.limit("5/minute")
@limiter.limit("20/hour")
async def reset_password(request: Request, body: ResetPasswordRequest, background: BackgroundTasks):
    if not body.new_password:
        raise HTTPException(status_code=400, detail="The new password is empty")

    with get_db() as conn:
        user = crud.get_user_by_email(conn, body.email)
        reset = crud.get_password_reset(conn, user["id"]) if user else None
        if not reset or reset["expires_at"] < ak.now_s() or reset["attempts"] >= ak.RESET_CODE_MAX_ATTEMPTS:
            raise HTTPException(status_code=400, detail=_RESET_FAILED)
        if not ak.reset_code_matches(body.code, reset["code_hash"]):
            crud.count_password_reset_attempt(conn, reset["id"])
            conn.commit()
            raise HTTPException(status_code=400, detail=_RESET_FAILED)

        crud.use_password_reset(conn, reset["id"])
        crud.reset_password(conn, user["id"], pwd_context.hash(body.new_password), ak.now_s())
        conn.commit()

    await invalidate_cached_user(user["id"])
    background.add_task(mailer.send_mail_logged, user["email"],
                        "VaultSync password changed", _CHANGED_MAIL)
    logger.info(f"🔑 RESET: password reset for user {user['id']}")
    return {"status": "ok"}


# --- Wrapped master key ---

def _fresh_user(user_id: int) -> dict:
    with get_db() as conn:
        user = crud.get_user_by_id(conn, user_id)
    if not user:
        raise HTTPException(status_code=401, detail="Unknown user")
    return user


@router.get("/key")
def get_key(current_user=Depends(get_current_user)):
    user = _fresh_user(current_user["id"])
    return {**ak.key_fields(user), "recovery_wrapped_key": user.get("recovery_wrapped_key")}


@router.put("/key")
async def put_key(body: WrappedKeyRequest, current_user=Depends(get_current_user)):
    for value in (body.wrapped_key, body.recovery_wrapped_key):
        if value is not None and len(value) > ak.MAX_WRAPPED_KEY_LEN:
            raise HTTPException(status_code=400, detail="Wrapped key too long")
    if body.wrapped_key == "":
        raise HTTPException(status_code=400, detail="wrapped_key can't be removed")

    with get_db() as conn:
        if body.wrapped_key is not None:
            crud.set_wrapped_key(conn, current_user["id"], body.wrapped_key)
        if body.recovery_wrapped_key is not None:
            crud.set_recovery_wrapped_key(conn, current_user["id"], body.recovery_wrapped_key or None)
        conn.commit()
    await invalidate_cached_user(current_user["id"])
    return ak.key_fields(_fresh_user(current_user["id"]))


@router.post("/key/reset-vault")
async def reset_vault(current_user=Depends(get_current_user)):
    """Last resort when the key is lost: deletes every file of the account.

    Only while the key is missing (after a password reset, before any device
    supplied it). Afterwards the key is derived from the current password,
    as for a new account.
    """
    user = _fresh_user(current_user["id"])
    if ak.key_status(user) != "missing":
        raise HTTPException(status_code=409, detail="The account's key is not missing")

    user_dir = os.path.realpath(os.path.join(STORAGE_DIR, str(user["id"])))
    if os.path.dirname(user_dir) != os.path.realpath(STORAGE_DIR):
        raise HTTPException(status_code=500, detail="Unexpected storage path")
    with get_db() as conn:
        crud.delete_all_user_files(conn, user["id"])
        crud.clear_key_reset(conn, user["id"])
        conn.commit()
    shutil.rmtree(user_dir, ignore_errors=True)
    await invalidate_cached_user(user["id"])
    logger.warning(f"🗑️ VAULT RESET: all files of user {user['id']} deleted after a lost key")
    return ak.key_fields(_fresh_user(user["id"]))


# --- Key transfer between the user's devices ---
#
# The server only relays. The new device posts an ephemeral P-256 public key
# and shows the user a code that never reaches the server; the user types it
# on a device that has the key, which encrypts the key to the new device with
# ECDH and that code. A server that swapped the public key would still not
# have the code. See the client's key_transfer.dart.

def _transfer_view(t: dict) -> dict:
    return {
        "id": t["id"],
        "device_name": t.get("device_name"),
        "public_key": t["requester_public_key"],
        "answered": t.get("payload") is not None,
        "responder_public_key": t.get("responder_public_key"),
        "payload": t.get("payload"),
        "created_at": t["created_at"],
        "expires_at": t["expires_at"],
    }


@router.post("/key-transfer")
@limiter.limit("10/minute")
def start_key_transfer(request: Request, body: KeyTransferRequest, current_user=Depends(get_current_user)):
    if not body.public_key or len(body.public_key) > ak.MAX_PUBLIC_KEY_LEN:
        raise HTTPException(status_code=400, detail="Bad public key")
    transfer_id = secrets.token_urlsafe(16)
    now = ak.now_s()
    with get_db() as conn:
        crud.create_key_transfer(conn, transfer_id, current_user["id"], (body.device_name or "")[:100],
                                 body.public_key, now, now + ak.TRANSFER_TTL_S)
        conn.commit()
        transfer = crud.get_key_transfer(conn, current_user["id"], transfer_id)
    return _transfer_view(transfer)


@router.get("/key-transfer")
def pending_key_transfer(current_user=Depends(get_current_user)):
    """The request a device that has the key should answer, if any."""
    with get_db() as conn:
        transfer = crud.get_key_transfer(conn, current_user["id"])
    if not transfer or transfer.get("payload") is not None:
        raise HTTPException(status_code=404, detail="No pending request")
    return _transfer_view(transfer)


@router.get("/key-transfer/{transfer_id}")
def get_key_transfer(transfer_id: str, current_user=Depends(get_current_user)):
    with get_db() as conn:
        transfer = crud.get_key_transfer(conn, current_user["id"], transfer_id)
    if not transfer:
        raise HTTPException(status_code=404, detail="Request expired")
    return _transfer_view(transfer)


@router.post("/key-transfer/{transfer_id}/answer")
def answer_key_transfer(transfer_id: str, body: KeyTransferAnswer, current_user=Depends(get_current_user)):
    if (not body.public_key or len(body.public_key) > ak.MAX_PUBLIC_KEY_LEN
            or not body.payload or len(body.payload) > ak.MAX_TRANSFER_PAYLOAD_LEN):
        raise HTTPException(status_code=400, detail="Bad answer")
    with get_db() as conn:
        ok = crud.answer_key_transfer(conn, current_user["id"], transfer_id, body.public_key, body.payload)
        conn.commit()
    if not ok:
        raise HTTPException(status_code=409, detail="Request expired or already answered")
    return {"status": "ok"}


@router.delete("/key-transfer/{transfer_id}")
def delete_key_transfer(transfer_id: str, current_user=Depends(get_current_user)):
    with get_db() as conn:
        crud.delete_key_transfer(conn, current_user["id"], transfer_id)
        conn.commit()
    return {"status": "ok"}
