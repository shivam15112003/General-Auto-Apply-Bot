"""Reuse generated documents only while their inputs and PDF bytes match."""

import hashlib
import json
import os
from pathlib import Path
import tempfile

from PyPDF2 import PdfReader


def document_backend(environ=None):
    environ = os.environ if environ is None else environ
    backend = environ.get("AUTO_APPLY_DOCS_BACKEND", "").strip().lower()
    if not backend:
        legacy_api = environ.get("AUTO_APPLY_DOCS_FORCE_API", "").strip().lower()
        backend = "api" if legacy_api in {"1", "true", "yes", "on"} else "browser"
    if backend not in {"api", "browser"}:
        raise ValueError("AUTO_APPLY_DOCS_BACKEND must be 'browser' or 'api'.")
    return backend


class ResumeDocumentCache:
    def __init__(self, base_dir, source_paths=()):
        self.base_dir = Path(base_dir).resolve()
        self.input_paths = sorted({
            self.base_dir / "job.txt",
            self.base_dir / "resume_and_cover_maker.py",
            *(Path(path).resolve() for path in source_paths),
        }, key=str)
        self.fingerprint = self._fingerprint()
        self.manifest_path = self.base_dir / ".resume_document_cache" / (self.fingerprint + ".json")

    def _fingerprint(self):
        inputs = []
        for path in self.input_paths:
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            inputs.append((str(path), digest))
        settings = {key: os.environ.get(key, "") for key in (
            "SUMMARY_MAX_WORDS", "SUMMARY_MAX_SENTENCES", "RESUME_TECH_SCALE", "RESUME_NONTECH_SCALE",
        )}
        return hashlib.sha256(json.dumps([1, inputs, settings], sort_keys=True).encode()).hexdigest()

    def inputs_unchanged(self):
        return self.fingerprint == self._fingerprint()

    def _pdf_record(self, path):
        path = Path(path).resolve()
        relative = path.relative_to(self.base_dir)
        if not path.is_file() or not len(PdfReader(path).pages):
            raise ValueError("Document is not a readable, nonempty PDF: " + str(path))
        return {"path": str(relative), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    def load(self):
        try:
            if not self.inputs_unchanged():
                return None
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            if data.get("version") != 1 or data.get("fingerprint") != self.fingerprint:
                return None
            outputs = {}
            for name in ("resume_pdf", "cover_pdf", "combined_pdf"):
                record = data["outputs"].get(name)
                if record is None and name == "combined_pdf":
                    outputs[name] = None
                    continue
                path = (self.base_dir / record["path"]).resolve()
                if self._pdf_record(path) != record:
                    return None
                outputs[name] = path
            return {**outputs, "company": str(data.get("company", "")), "role": str(data.get("role", ""))}
        except Exception:
            return None

    def save(self, resume_pdf, cover_pdf, combined_pdf=None, *, company="", role=""):
        if not self.inputs_unchanged():
            raise RuntimeError("Resume inputs changed during generation; regenerate for the current job/source files.")
        outputs = {"resume_pdf": self._pdf_record(resume_pdf), "cover_pdf": self._pdf_record(cover_pdf),
                   "combined_pdf": self._pdf_record(combined_pdf) if combined_pdf else None}
        data = {"version": 1, "fingerprint": self.fingerprint, "outputs": outputs,
                "company": company, "role": role}
        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.manifest_path.parent,
                                             suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(data, handle, indent=2)
            os.replace(temporary, self.manifest_path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
