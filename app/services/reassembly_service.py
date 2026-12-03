import logging

from ..config import get_encrypted_block_size
from .block_crypto import decrypt_block, format_of

logger = logging.getLogger("VaultSync")


class ReassemblyService:
    def decrypt_block(self, encrypted_data: bytes, key: bytes, index: int = 0) -> bytes:
        """Decrypts one block of either format (see block_crypto)."""
        return decrypt_block(encrypted_data, key, index)

    def reassemble_file(self, encrypted_file_path: str, output_path: str, key: bytes, original_size: int):
        """
        Reads an encrypted file, decrypts it block by block, and writes to output_path.
        The block size follows the blob's format, read from its first block.
        """
        with open(encrypted_file_path, "rb") as fin, open(output_path, "wb") as fout:
            fmt = format_of(fin.read(7))
            if not fmt:
                raise ValueError("Blob has no VaultSync header")
            fin.seek(0)
            enc_block_size = get_encrypted_block_size(original_size, fmt)
            bytes_processed = 0
            index = 0
            while True:
                block = fin.read(enc_block_size)
                if not block:
                    break

                decrypted = decrypt_block(block, key, index, fmt)
                index += 1

                write_len = min(len(decrypted), original_size - bytes_processed)
                if write_len > 0:
                    fout.write(decrypted[:write_len])
                    bytes_processed += write_len

        return output_path


reassembly_service = ReassemblyService()
