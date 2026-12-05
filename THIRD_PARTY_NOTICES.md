# Third-Party Notices

This package includes third-party components in `pdf_vector_importer/lib`,
including PyMuPDF and MuPDF runtime files.

## PyMuPDF / MuPDF

- Project: PyMuPDF
- Upstream: https://github.com/pymupdf/PyMuPDF
- Bundled version: 1.28.2, official `pymupdf-1.28.2-cp310-abi3-win_amd64.whl`
- Wheel SHA-256: `ebd244918798502d7b4504c90410d1711a4d7675a32584ca30f1bab419ecbffe`
- The matching [PyMuPDF 1.28.2 source distribution](https://pypi.org/project/PyMuPDF/1.28.2/#files)
  is named `pymupdf-1.28.2.tar.gz`. Its SHA-256 is
  `5e0be7908a715aa20333caddd73f1d6f01e4cd0c26e869fa2dd0b7f344da2249`.
- The runtime and `extra.py` repair copy preserve upstream bytes, including its
  Windows relative-import identity check. Development SDK files are excluded.
- License model: AGPL-3.0-or-later or commercial licensing (Artifex)
- Notes: Release ZIPs bundle runtime files for convenience. If you
  redistribute this package, preserve upstream notices and comply with
  applicable third-party license terms.

The installed add-on includes the full GNU Affero General Public License v3
in `pdf_vector_importer/licenses/AGPL-3.0.txt`. The bundled metadata is in

- `pdf_vector_importer/lib/pymupdf-*.dist-info/METADATA`
- `pdf_vector_importer/lib/pymupdf-*.dist-info/COPYING`

## FontTools

- Project: FontTools
- Upstream: https://github.com/fonttools/fonttools
- Bundled version: 4.60.2, official `py3-none-any` wheel (Python 3.9+)
- License: MIT
- Purpose: repairs exact PDF Unicode-to-glyph mappings in embedded font
  programs so native Text and 3D Text remain the requested representation.

The bundled notices are preserved at:

- `pdf_vector_importer/lib/fonttools-4.60.2.dist-info/licenses/LICENSE`
- `pdf_vector_importer/lib/fonttools-4.60.2.dist-info/licenses/LICENSE.external`
