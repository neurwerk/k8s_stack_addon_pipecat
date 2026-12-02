"""Checksum-verified loader for explicitly trusted complete apps, not a sandbox."""

import gzip
import hashlib
import json
import os
import re
import tarfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

import boto3
from botocore.config import Config

from neurwerk_pipecat import __version__

MAX_ARCHIVE = 16 * 1024 * 1024
MAX_EXPANDED = 64 * 1024 * 1024
MAX_FILES = 128


def extract(
    archive: Path, target: Path, expected_hash: str, expected_app: str | None = None
) -> None:
    if not re.fullmatch(r"[a-f0-9]{64}", expected_hash):
        raise ValueError("Expected exact SHA-256")
    if archive.stat().st_size > MAX_ARCHIVE:
        raise ValueError("Archive too large")
    if hashlib.sha256(archive.read_bytes()).hexdigest() != expected_hash:
        raise ValueError("Bundle hash mismatch")
    # Bound decompression BEFORE tarfile parses PAX/GNU extension headers; those can
    # otherwise allocate memory before a regular member's size can be inspected.
    with TemporaryDirectory() as temporary:
        raw = Path(temporary) / "bundle.tar"
        total = 0
        with gzip.open(archive, "rb") as compressed, raw.open("xb") as output:
            while chunk := compressed.read(65536):
                total += len(chunk)
                if total > MAX_EXPANDED + MAX_FILES * 2048:
                    raise ValueError("Decompressed archive limit exceeded")
                output.write(chunk)
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=target.parent, prefix=".bundle-") as staging:
            staged = Path(staging) / "verified"
            staged.mkdir()
            extract_tar(raw, staged)
            validate_manifest(staged, expected_app)
            # emptyDir survives container restarts: reuse only the exact verified tree.
            if target.is_symlink() or (
                target.exists() and (not target.is_dir() or any(target.iterdir()))
            ):
                if not matching_bundle(staged, target):
                    raise ValueError("Existing bundle does not match verified archive")
                return
            # Publish only a fully validated bundle, on the destination filesystem.
            staged.replace(target)


def matching_bundle(verified: Path, target: Path) -> bool:
    if target.is_symlink() or not target.is_dir():
        return False
    expected = {path.relative_to(verified) for path in verified.rglob("*")}
    if expected != {path.relative_to(target) for path in target.rglob("*")}:
        return False
    for relative in expected:
        source, retained = verified / relative, target / relative
        if retained.is_symlink() or source.is_dir() != retained.is_dir():
            return False
        if source.is_file() and (
            not retained.is_file() or source.read_bytes() != retained.read_bytes()
        ):
            return False
    return True


def extract_tar(archive: Path, target: Path) -> None:
    # Never extract until ALL headers and the complete expanded-size bound are checked.
    with tarfile.open(archive, "r:") as source:
        files = []
        names = set()
        size = 0
        for member in source:
            name = PurePosixPath(member.name)
            if (
                not member.isfile()
                or member.sparse is not None
                or name.is_absolute()
                or ".." in name.parts
                or "\\" in member.name
                or not name.parts
                or any(part.startswith(".") for part in name.parts)
                or str(name) in names
            ):
                raise ValueError("Unsafe bundle member")
            names.add(str(name))
            size += member.size
            files.append(member)
            if len(files) > MAX_FILES or size > MAX_EXPANDED:
                raise ValueError("Expanded bundle limit exceeded")
        if target.exists() and any(target.iterdir()):
            raise ValueError("Target must be empty")
        for member in files:
            destination = target / member.name
            destination.parent.mkdir(parents=True, exist_ok=True)
            stream = source.extractfile(member)
            assert stream
            with destination.open("xb") as output:
                while chunk := stream.read(65536):
                    output.write(chunk)
            destination.chmod(0o444)
    validate_manifest(target)


def validate_manifest(target: Path, expected_app: str | None = None) -> Path:
    manifest = json.loads((target / "manifest.json").read_text())
    if not isinstance(manifest, dict) or set(manifest) != {
        "id",
        "runtimeVersion",
        "entrypoint",
        "requirements",
        "files",
    }:
        raise ValueError("Invalid app manifest fields")
    if manifest["runtimeVersion"] != __version__:
        raise ValueError("Incompatible script runtime")
    entrypoint = manifest["entrypoint"]
    if not isinstance(entrypoint, str) or not re.fullmatch(r"[a-z][a-z0-9_]*\.py", entrypoint):
        raise ValueError("Entrypoint must be a root-level Python file")
    path = target / entrypoint
    if not path.is_file() or path.is_symlink():
        raise ValueError("Missing script entrypoint")
    if not isinstance(manifest["id"], str) or not re.fullmatch(
        r"[a-z](?:[a-z0-9-]{0,38}[a-z0-9])?", manifest["id"]
    ):
        raise ValueError("Invalid app ID")
    if expected_app is not None and manifest["id"] != expected_app:
        raise ValueError("Bundle app identity mismatch")
    files = manifest["files"]
    actual = {str(p.relative_to(target)) for p in target.rglob("*") if p.is_file()}
    if (
        not isinstance(files, list)
        or any(not isinstance(name, str) for name in files)
        or len(set(files)) != len(files)
        or "manifest.json" in files
        or actual != set(files) | {"manifest.json"}
    ):
        raise ValueError("Manifest files do not match bundle")
    requirements = manifest["requirements"]
    if requirements is not None:
        if not isinstance(requirements, str) or requirements not in files:
            raise ValueError("Missing dependency lock")
        validate_requirements((target / requirements).read_text())
    return path


def validate_requirements(text: str) -> None:
    for line in text.replace("\\\n", " ").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]*==[A-Za-z0-9][A-Za-z0-9_.+!-]*"
            r"(?:\s+--hash=sha256:[a-f0-9]{64})+",
            line,
        ):
            raise ValueError("Dependencies require exact versions and SHA-256 hashes")


def bundle_reference(endpoint: str, bucket: str) -> tuple[str, str]:
    """Resolve only this app's configured channel; bootstrap pins cover first installation."""
    bootstrap = (os.environ["S3_KEY"], os.environ["BUNDLE_SHA256"])
    channel = os.environ.get("BUNDLE_CHANNEL")
    if channel and os.environ.get("BUNDLE_RUNTIME_VERSION") != __version__:
        raise ValueError("Incompatible channel runtime contract")
    raw = os.environ.get("BUNDLE_CHANNEL_RELEASE", "")
    if not channel or not raw:
        return bootstrap
    if len(raw) > 8192:
        raise ValueError("Channel release is too large")
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) != {
        "app",
        "endpoint",
        "bucket",
        "channel",
        "runtimeVersion",
        "key",
        "sha256",
    }:
        raise ValueError("Invalid channel release")
    policy = {
        "app": os.environ["BUNDLE_APP_ID"],
        "endpoint": endpoint,
        "bucket": bucket,
        "channel": channel,
        "runtimeVersion": __version__,
    }
    if any(value[key] != expected for key, expected in policy.items()):
        return (
            bootstrap  # An annotation from a previous source policy is not a release for this one.
        )
    digest = value["sha256"]
    if (
        not isinstance(digest, str)
        or not re.fullmatch(r"[a-f0-9]{64}", digest)
        or value["key"] != f"pipecat/{policy['app']}/{digest}.tar.gz"
    ):
        raise ValueError("Invalid channel bundle reference")
    return value["key"], digest


def load_bundle() -> None:
    target = Path(os.environ.get("BUNDLE_TARGET", "/scripts/bundle"))
    endpoint = os.environ["S3_ENDPOINT"]
    bucket = os.environ["S3_BUCKET"]
    key, digest = bundle_reference(endpoint, bucket)
    if not endpoint.startswith(("https://", "http://")):
        raise ValueError("Invalid S3 endpoint")
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        config=Config(
            signature_version="s3v4",
            connect_timeout=10,
            read_timeout=30,
            retries={"max_attempts": 2},
            s3={"addressing_style": "path"},
        ),
    )
    try:
        result = client.get_object(Bucket=bucket, Key=key)
        try:
            if result["ContentLength"] > MAX_ARCHIVE:
                raise ValueError("Archive too large")
            with TemporaryDirectory() as temporary:
                path = Path(temporary) / "bundle.tar.gz"
                size = 0
                with path.open("xb") as output:
                    for chunk in result["Body"].iter_chunks(65536):
                        size += len(chunk)
                        if size > MAX_ARCHIVE:
                            raise ValueError("Archive too large")
                        output.write(chunk)
                extract(path, target, digest, os.environ.get("BUNDLE_APP_ID"))
        finally:
            result["Body"].close()
    finally:
        client.close()


def main() -> None:
    try:
        load_bundle()
    except Exception:
        # S3 errors may include request-signing details. Do not print service payloads.
        raise SystemExit("Private script initialization failed") from None
