from typing import List, Optional
from pydantic import BaseModel, EmailStr

class UserLogin(BaseModel):
    email: EmailStr
    password: str

class UserRegister(BaseModel):
    email: EmailStr
    password: str
    username: Optional[str] = None

class FileRequest(BaseModel):
    filename: str

class RestoreRequest(BaseModel):
    path: str
    version_id: str

class BlockCheckRequest(BaseModel):
    path: str
    blocks: List[str]
    # Block format the hashes were computed in (1 = NEOSYNC/CBC, 2 = NEOSYN2/GCM).
    # Clients from before format 2 don't send it.
    format: int = 1

class BlockDownloadRequest(BaseModel):
    path: str
    indices: List[int]

class FinalizeRequest(BaseModel):
    path: str
    hash: str
    size: Optional[int] = None
    updated_at: int
    device_name: str = "Unknown"

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ResetPasswordRequest(BaseModel):
    email: EmailStr
    code: str
    new_password: str

class WrappedKeyRequest(BaseModel):
    # Each field left out is left as it is; recovery_wrapped_key "" removes it.
    wrapped_key: Optional[str] = None
    recovery_wrapped_key: Optional[str] = None

class KeyTransferRequest(BaseModel):
    public_key: str
    device_name: Optional[str] = None

class KeyTransferAnswer(BaseModel):
    public_key: str
    payload: str

class TokenRefreshRequest(BaseModel):
    refresh_token: str

class RomMSyncRequest(BaseModel):
    path: str
    key: str # User's ZK key (base64 or hex)

class RomMPullRequest(BaseModel):
    rom_id: int
    # `target_path` is accepted for backward compatibility but unused server-side:
    # the pull endpoint streams plaintext bytes back to the client so the client
    # can encrypt locally and upload via the normal /upload flow. The client picks
    # the destination path itself.
    target_path: Optional[str] = None
