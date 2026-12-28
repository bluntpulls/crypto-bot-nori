from __future__ import annotations

import importlib
from types import ModuleType


class AwsKmsOptionalDependencyUnavailable(RuntimeError):
    """The optional AWS KMS SDK is not installed."""


def load_boto3() -> ModuleType:
    """Load boto3 only when an explicitly enabled AWS KMS adapter requests it."""
    try:
        return importlib.import_module("boto3")
    except ModuleNotFoundError as exc:
        if exc.name != "boto3":
            raise
        raise AwsKmsOptionalDependencyUnavailable(
            "AWS KMS support requires the optional boto3 dependency; "
            "install requirements-aws-kms.txt"
        ) from exc
