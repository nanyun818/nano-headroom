"""nano-headroom: Zero-dependency reversible context compression (CCR) for AI coding agents."""

from .aligner import AlignedPrompt, CacheAligner
from .crushers import LogCrusher, SmartCrusher, TableCrusher, TextCrusher, TracebackCrusher
from .engine import CompressedResult, HeadroomEngine
from .router import ContentRouter, Modality
from .store import CCRRecord, CCRStore

__version__ = "0.1.0"

__all__ = [
    "AlignedPrompt",
    "CacheAligner",
    "CCRRecord",
    "CCRStore",
    "CompressedResult",
    "ContentRouter",
    "HeadroomEngine",
    "LogCrusher",
    "Modality",
    "SmartCrusher",
    "TableCrusher",
    "TextCrusher",
    "TracebackCrusher",
    "__version__",
]
