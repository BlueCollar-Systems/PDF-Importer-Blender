from __future__ import annotations

import hashlib
import inspect
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
CORE_ROOT = REPO_ROOT / "pdf_vector_importer" / "pdfcadcore"
sys.path.insert(0, str(REPO_ROOT / "pdf_vector_importer"))

from pdfcadcore import primitive_extractor  # noqa: E402


# September 12: drawing-list reuse and FIFO glyph queues were reviewed with
# full-field equivalence on ten drawing pages plus fraction/layout regressions.
# No fraction predicate, scale, source-character proof, or renderer changed.
# Previous reviewed hash: ab6d03e38066c42214e6272f503a0aef5bf53d50fbd0c8aafa91cc0c8b3e6538.
# September 16: extended vector clip fills retain grouped contour metadata.
# Overlapping source strokes also keep their polygon vertices, avoiding circle-fit
# crescents around exact masks. Text/fraction/source-character proofs are unchanged.
# September 17: additive raw paint RGB/alpha/order survives beside unchanged
# legacy composite colors; finite integer order validation rejects invented order.
# September 17: preserve original MuPDF affine character quads; synthesized
# recovered font-metric shear is rejected by anisotropic/sheared source tests.
# September 17: a single filled contour with an exactly repeated endpoint is
# closed even without h; no tolerance-based closure or compound-hole changes.
# September 19: a literal single open unfilled line retains both exact source
# endpoints, including zero-length and sub-cleanup-tolerance round-cap strokes.
# Source font metrics, fraction layout and all other cleanup routes are unchanged.
# September 20: six lines on the text path call glyph_code_recovery before
# anything derives from the text dictionary. A span whose raw glyph codes are
# not proven is left byte for byte as MuPDF delivered it, so no fraction
# predicate, layout rule or source-character proof changed here.
# This is the reviewed integration output: current main plus the fraction-core
# port. It deliberately does not claim that these combined bytes were approved
# independently before the merge review.
# September 30: original renderer character program binding disambiguates
# complementary subsets and annotation appearance resources. Reviewed alongside
# exact source affine and stacked-fraction regression coverage.
# October 10: a span is placed per character only when every visible character
# has a text-trace glyph id. Pattern-filled text without those ids stays one
# editable object instead of cancelling the page. Render mode 3 (no fill or
# stroke bits) is not imported; that hidden OCR layer is not ink. A
# whitespace-only span whose box has no area is not ink either.
# October 11: main's verified character-program glyph id and synthetic-spacing
# fields are kept beside those filters. Fraction predicates, scale, and
# source-character proofs are unchanged.
# Rotated neighboring dimensions must retain separate integer and fraction runs.
# Verified component cells expand an embedded composite ligature into editable
# letters without altering fraction recognition or unbound character placement.
REVIEWED_COMBINED_SUCCESSOR_SHA256 = (
    "508d0fd01533aa2ec6a8d2c290502cc2d23743449acab7ea2d6efa1f3804c3d4"
)


def test_shared_core_matches_reviewed_combined_successor() -> None:
    raw = (CORE_ROOT / "primitive_extractor.py").read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(raw).hexdigest() == REVIEWED_COMBINED_SUCCESSOR_SHA256


def test_obsolete_stacked_fraction_scale_clamp_is_absent() -> None:
    source = inspect.getsource(primitive_extractor)
    assert "_FRAC_STACKED_SCALE" not in source
    assert "font_size * 0.6" not in source
