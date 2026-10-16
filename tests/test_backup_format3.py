import secrets
import pytest
from flowmory import backup

def test_format3_roundtrip():
    root_key_R = secrets.token_bytes(32)
    sample_payload = b"test payload content for Flowmory format 3 snapshot" * 50
    
    package_bytes, header = backup.encrypt_format3(
        sample_payload,
        root_key_R,
        vault_id="vlt_test123",
        snapshot_id="snap_001",
    )
    assert package_bytes.startswith(b"LWM3")
    assert header["format_version"] == 3
    assert header["crypto_suite"] == "flowmory-aes256-gcm-hkdf-sha256-v1"
    assert header["vault_id"] == "vlt_test123"
    assert header["payload_bytes"] == len(sample_payload)
    
    decrypted_tar, dec_header = backup.decrypt_format3(package_bytes, root_key_R)
    assert decrypted_tar == sample_payload
    assert dec_header["snapshot_id"] == "snap_001"

def test_format3_wrong_key_fails():
    root_key_R = secrets.token_bytes(32)
    wrong_key = secrets.token_bytes(32)
    sample_payload = b"sensitive memory data"
    
    package_bytes, _ = backup.encrypt_format3(
        sample_payload,
        root_key_R,
        vault_id="vlt_test",
        snapshot_id="snap_002",
    )
    with pytest.raises(ValueError, match="Key unwrap failed"):
        backup.decrypt_format3(package_bytes, wrong_key)

def test_format3_tampered_ciphertext_fails():
    root_key_R = secrets.token_bytes(32)
    sample_payload = b"original unmodified data"
    
    package_bytes, _ = backup.encrypt_format3(
        sample_payload,
        root_key_R,
        vault_id="vlt_test",
        snapshot_id="snap_003",
    )
    # Tamper with the last byte of ciphertext
    tampered = bytearray(package_bytes)
    tampered[-1] ^= 0x01
    
    with pytest.raises(ValueError, match="Payload decryption failed"):
        backup.decrypt_format3(bytes(tampered), root_key_R)

def test_format3_invalid_magic():
    with pytest.raises(ValueError, match="expected LWM3 magic"):
        backup.decrypt_format3(b"BAD1234567890", secrets.token_bytes(32))
