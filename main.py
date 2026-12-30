"""Offline sandbox shim for the alpunnakoh-fx-desk entry.

The scored artefact in this sandbox is the bind receipt, not a trade:
the multi-pair EMA forex bot itself runs live outside the sandbox
(python/bot.py, polling every few minutes against the paper venue).
All this entrypoint must do, deterministically and with no network,
is republish the committed PREDICTED.json receipt into the output
directory exactly as committed -- same bytes, no re-serialisation,
no newline munging -- so the harness can verify the bind.

Implementation notes (authored for this entry):
  * stream the file in fixed 64 KiB chunks instead of loading it
    whole, so the copy stays correct whatever size the receipt is;
  * digest both sides while copying and refuse to report success
    unless the SHA-256 of what landed equals the source digest;
  * write to a sibling temp file first and rename it into place,
    so a crash mid-copy never leaves a truncated receipt behind.
"""

import hashlib
import os
import sys

CHUNK_BYTES = 64 * 1024
RECEIPT_NAME = "PREDICTED.json"


def _env_dir(variable, fallback):
    """Return the directory named by `variable`, or `fallback`."""
    value = os.environ.get(variable, "").strip()
    return value if value else fallback


def _copy_with_digest(source_path, temp_path):
    """Copy source to temp in chunks; return (byte_count, sha256_hex)."""
    digest = hashlib.sha256()
    total = 0
    with open(source_path, "rb") as reader:
        with open(temp_path, "wb") as writer:
            while True:
                block = reader.read(CHUNK_BYTES)
                if not block:
                    break
                digest.update(block)
                writer.write(block)
                total += len(block)
            writer.flush()
            os.fsync(writer.fileno())
    return total, digest.hexdigest()


def _digest_of(path):
    """SHA-256 hex digest of an existing file, read in chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(CHUNK_BYTES), b""):
            digest.update(block)
    return digest.hexdigest()


def publish_receipt(bot_dir, output_dir):
    """Copy the receipt from bot_dir into output_dir; return exit code."""
    source_path = os.path.join(bot_dir, RECEIPT_NAME)
    final_path = os.path.join(output_dir, RECEIPT_NAME)
    temp_path = final_path + ".partial"
    if not os.path.isfile(source_path):
        print("receipt missing: %s" % source_path, file=sys.stderr)
        return 1
    if os.path.getsize(source_path) == 0:
        # An empty receipt can never verify; fail loudly instead of
        # publishing zero bytes that look like a successful run.
        print("receipt is empty: %s" % source_path, file=sys.stderr)
        return 1
    os.makedirs(output_dir, exist_ok=True)
    try:
        copied, source_digest = _copy_with_digest(source_path, temp_path)
        landed_digest = _digest_of(temp_path)
        if landed_digest != source_digest:
            print(
                "digest mismatch after copy: %s != %s"
                % (landed_digest, source_digest),
                file=sys.stderr,
            )
            os.unlink(temp_path)
            return 1
        os.replace(temp_path, final_path)
    except OSError as error:
        print("could not publish receipt: %s" % error, file=sys.stderr)
        try:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
        except OSError:
            pass
        return 1
    print("published %s (%d bytes, sha256 %s)" % (RECEIPT_NAME, copied, source_digest))
    return 0


def main(argv=None):
    """Resolve sandbox directories from the environment and publish."""
    bot_dir = _env_dir("MAKEFUN_BOT_DIR", "/bot")
    output_dir = _env_dir("MAKEFUN_OUTPUT_DIR", "/output")
    return publish_receipt(bot_dir, output_dir)


if __name__ == "__main__":
    sys.exit(main())
