"""Bound native media work across engine reads and desktop previews."""
from concurrent.futures import ThreadPoolExecutor

# Threads start lazily. Bound decoded image memory separately from PyMuPDF.
image_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="xuloom-image")

# Keep all PyMuPDF work on a single thread. A cancelled reader may still be inside native code,
# so the worker, not an asyncio lock owned by the caller, serializes access.
pdf_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="xuloom-pdf")
