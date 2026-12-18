"""Local sentence vectors on this machine's CPU: intfloat/multilingual-e5-small,
int8 ONNX (onnxruntime + tokenizers), for searching past conversations
(core/conversation_index.py). No network, no model provider.

Measured on the X230 (i5-3320M, no AVX2), 2026-12-15: 48 ms a query (p90 68),
1.3 s to load, ~0.5 GB resident while loaded, 6 chunks/s in bulk at nice 10
with 2 threads. Tool selection stays on the Gateway's embeddings
(execution/tool_index.py): there the local model picked worse.

The model loads on first use and unloads after IDLE_SECONDS without one, so
it holds no memory between uses. Missing files or packages: available() is
False and callers fall back to keyword search.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

MODEL = "multilingual-e5-small-int8"
MODEL_DIR = (
    Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    / "omarchy-ai/models/multilingual-e5-small"
)
THREADS = 2
MAX_TOKENS = 512
IDLE_SECONDS = 600.0
DIM = 384

_lock = threading.Lock()
_loaded: dict = {}  # {"session", "tokenizer", "inputs"} while loaded
_last_use = 0.0
_reaper: threading.Thread | None = None


def available() -> bool:
    """The model files and both packages are there."""
    if (
        not (MODEL_DIR / "onnx/model_quantized.onnx").is_file()
        or not (MODEL_DIR / "tokenizer.json").is_file()
    ):
        return False
    try:
        import onnxruntime  # noqa: F401
        import tokenizers  # noqa: F401
    except ImportError:
        return False
    return True


def _load() -> dict:
    import onnxruntime as ort
    from tokenizers import Tokenizer

    options = ort.SessionOptions()
    options.intra_op_num_threads = THREADS
    options.inter_op_num_threads = 1
    options.add_session_config_entry(
        "session.intra_op.allow_spinning", "0"
    )  # no busy-wait between batches
    session = ort.InferenceSession(
        str(MODEL_DIR / "onnx/model_quantized.onnx"),
        options,
        providers=["CPUExecutionProvider"],
    )
    tokenizer = Tokenizer.from_file(str(MODEL_DIR / "tokenizer.json"))
    tokenizer.enable_truncation(MAX_TOKENS)
    tokenizer.enable_padding()
    return {
        "session": session,
        "tokenizer": tokenizer,
        "inputs": {i.name for i in session.get_inputs()},
    }


def _reap() -> None:
    global _reaper
    while True:
        time.sleep(30)
        with _lock:
            if _loaded and time.monotonic() - _last_use > IDLE_SECONDS:
                _loaded.clear()
                log.info(
                    "Local embeddings: model unloaded after %.0f s idle", IDLE_SECONDS
                )
            if not _loaded:
                _reaper = None
                return


def embed(texts: list[str], kind: str = "passage") -> list[list[float]]:
    """Unit vectors for `texts`; kind "query" for a search, "passage" for what
    is searched (e5's prefixes). Raises when the model is not available."""
    global _last_use, _reaper
    import numpy as np

    if not texts:
        return []
    with _lock:
        if not _loaded:
            started = time.monotonic()
            _loaded.update(_load())
            log.info(
                "Local embeddings: %s loaded in %.1f s",
                MODEL,
                time.monotonic() - started,
            )
        if _reaper is None:
            _reaper = threading.Thread(
                target=_reap, name="local-embed-reaper", daemon=True
            )
            _reaper.start()
        _last_use = time.monotonic()
        session, tokenizer, inputs = (
            _loaded["session"],
            _loaded["tokenizer"],
            _loaded["inputs"],
        )
        encoded = tokenizer.encode_batch([f"{kind}: {t}" for t in texts])
        ids = np.array([e.ids for e in encoded], dtype=np.int64)
        mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in inputs:
            feed["token_type_ids"] = np.zeros_like(ids)
        out = session.run(None, feed)[0]
        _last_use = time.monotonic()
    pooled = (out * mask[..., None]).sum(1) / mask.sum(1, keepdims=True)
    pooled /= np.linalg.norm(pooled, axis=1, keepdims=True)
    return pooled.astype(np.float32).tolist()


def unload() -> None:
    with _lock:
        _loaded.clear()
