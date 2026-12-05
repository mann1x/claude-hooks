"""install.py for the reranker (ch-37): the split CUDA download, the
+rerank composites, and the embedder / reranker / both step."""
from __future__ import annotations

import hashlib
import io
import sys
import tarfile
from pathlib import Path
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import install  # noqa: E402


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _scripted(answers):
    it = iter(answers)

    def fn(prompt=""):
        try:
            return next(it)
        except StopIteration:
            raise AssertionError(f"unscripted question: {prompt!r}")
    return fn


class TestSplitFetch:
    ASSET = "both-cuda-linux.llamafile"

    def _release(self, tmp_path, payload: bytes):
        """A .tar.gz of ASSET cut in two, as oc_split.sh makes it, and
        the SHA file naming all three."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            info = tarfile.TarInfo(self.ASSET)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        blob = buf.getvalue()
        half = len(blob) // 2
        parts = {f"{self.ASSET}.tar.gz.part0": blob[:half],
                 f"{self.ASSET}.tar.gz.part1": blob[half:]}
        sums = tmp_path / "SHA256SUMS.composite"
        sums.write_text("".join(f"{_sha(b)}  {n}\n" for n, b in
                                {self.ASSET: payload, **parts}.items()))
        return parts, sums

    def _fake_download(self, parts):
        def dl(target, *, tag, asset, sha256="", dry_run=False, **kw):
            data = parts[asset]
            if sha256 and _sha(data) != sha256:
                return False
            Path(target).write_bytes(data)
            return True
        return dl

    def test_joins_extracts_and_checks(self, tmp_path):
        payload = b"MZ" + b"x" * 5000
        parts, sums = self._release(tmp_path, payload)
        spec = {"asset": self.ASSET, "tag": "t", "parts": 2}
        target = tmp_path / self.ASSET
        with patch.object(install, "_LLAMAFILE_SHA_FILE", sums), \
                patch.object(install, "_download_composite_llamafile",
                             self._fake_download(parts)):
            assert install._fetch_composite(spec, target) is True
        assert target.read_bytes() == payload
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
            ["SHA256SUMS.composite", self.ASSET])

    def test_a_wrong_extract_is_not_kept(self, tmp_path):
        parts, sums = self._release(tmp_path, b"MZ" + b"y" * 100)
        sums.write_text(sums.read_text().replace(
            _sha(b"MZ" + b"y" * 100), "0" * 64))
        spec = {"asset": self.ASSET, "tag": "t", "parts": 2}
        target = tmp_path / self.ASSET
        with patch.object(install, "_LLAMAFILE_SHA_FILE", sums), \
                patch.object(install, "_download_composite_llamafile",
                             self._fake_download(parts)):
            assert install._fetch_composite(spec, target) is False
        assert not target.exists()
        assert [p.name for p in tmp_path.iterdir()] == ["SHA256SUMS.composite"]

    def test_a_missing_part_sha_refuses(self, tmp_path):
        parts, sums = self._release(tmp_path, b"MZ")
        sums.write_text(sums.read_text().splitlines()[0] + "\n")
        spec = {"asset": self.ASSET, "tag": "t", "parts": 2}
        with patch.object(install, "_LLAMAFILE_SHA_FILE", sums), \
                patch.object(install, "_download_composite_llamafile",
                             self._fake_download(parts)):
            assert install._fetch_composite(spec, tmp_path / self.ASSET) is False


class TestComposites:
    def test_every_rerank_composite_is_pinned(self):
        for key, spec in install._EMBEDDER_COMPOSITES.items():
            if not spec.get("reranker"):
                continue
            assert install._read_committed_composite_sha(spec["asset"]), key
            for i in range(int(spec.get("parts") or 0)):
                assert install._read_committed_composite_sha(
                    f"{spec['asset']}.tar.gz.part{i}"), (key, i)

    @pytest.mark.parametrize("key,want", [
        ("vulkan", "vulkan+rerank"), ("cuda-linux", "cuda-linux+rerank"),
        ("cuda-win+rerank", "cuda-win+rerank"), ("legacy", "vulkan+rerank"),
        ("", "vulkan+rerank")])
    def test_rerank_variant(self, key, want):
        assert install._rerank_variant(key) == want


def _cfg(tmp_path, **emb):
    path = tmp_path / install._EMBEDDER_COMPOSITES["vulkan"]["asset"]
    return {"embedding": {"enabled": True, "llamafile_path": str(path),
                          "host": "0.0.0.0", "mode": "vulkan", **emb}}


class TestStep:
    def test_both_moves_the_embedder_to_the_rerank_build(self, tmp_path):
        cfg = _cfg(tmp_path)
        with patch.object(install, "_LLAMAFILE_DIST_DIR", tmp_path), \
                patch.object(install, "_fetch_composite",
                             return_value=True) as fetch, \
                patch("builtins.input", _scripted(["3"])):
            install._setup_reranker(cfg, non_interactive=False, dry_run=False)
        asset = install._EMBEDDER_COMPOSITES["vulkan+rerank"]["asset"]
        assert fetch.call_args[0][0]["asset"] == asset
        assert cfg["embedding"]["llamafile_path"] == str(tmp_path / asset)
        r = cfg["reranker"]
        assert r["enabled"] and r["port"] == 38093 and r["host"] == "0.0.0.0"
        assert "mode" not in r  # follows the embedder

    def test_embedder_only_turns_an_existing_reranker_off(self, tmp_path):
        cfg = _cfg(tmp_path)
        cfg["reranker"] = {"enabled": True, "port": 38093}
        with patch("builtins.input", _scripted(["1"])):
            install._setup_reranker(cfg, non_interactive=False, dry_run=False)
        assert cfg["reranker"]["enabled"] is False

    def test_non_interactive_writes_nothing_new(self, tmp_path):
        cfg = _cfg(tmp_path)
        install._setup_reranker(cfg, non_interactive=True, dry_run=False)
        assert "reranker" not in cfg

    def test_reranker_alone_gets_its_own_backend(self, tmp_path):
        cfg = {}
        with patch.object(install, "_LLAMAFILE_DIST_DIR", tmp_path), \
                patch.object(install, "_host_platform", return_value="linux-x86_64"), \
                patch.object(install, "_fetch_composite", return_value=True), \
                patch.object(install, "_ask_embedding_backend", return_value={
                    "mode": "vulkan", "device": "RENOIR", "pci": "",
                    "vulkan_icd": ""}), \
                patch("builtins.input", _scripted(["2", "vulkan+rerank", "n"])):
            install._setup_reranker(cfg, non_interactive=False, dry_run=False)
        r = cfg["reranker"]
        assert r["mode"] == "vulkan" and r["device"] == "RENOIR"
        assert r["llamafile_path"].endswith(
            install._EMBEDDER_COMPOSITES["vulkan+rerank"]["asset"])
        assert r["host"] == "127.0.0.1"
        assert "embedding" not in cfg
