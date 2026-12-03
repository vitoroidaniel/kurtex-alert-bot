"""Restricted V2 worker jobs; no arbitrary URL, filesystem path or SQL input."""
from backend.storage.object_rehearsal import verify_object, validate_key

def verify_rehearsal_object(key, expected_size):
    validate_key(key)
    if type(expected_size) is not int or expected_size<0:
        raise ValueError("Invalid expected object size")
    return verify_object(key,expected_size)
