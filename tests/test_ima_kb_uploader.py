"""
tests for ima_kb_uploader — file detection, API error handling
"""

from pathlib import Path
import subprocess
from types import SimpleNamespace
import urllib.error

import pytest
import src.xueqiu_analyzer.ima_kb_uploader as mod
from src.xueqiu_analyzer.ima_kb_uploader import (
    StrictUploadError,
    _api_once,
    _detect_media_type,
    upload_file,
    upload_file_strict,
    upload_csv_set,
)


class TestDetectMediaType:

    def test_csv(self):
        mt, ct = _detect_media_type("data.csv")
        assert mt == 5
        assert ct == "text/csv"

    def test_pdf(self):
        mt, ct = _detect_media_type("report.pdf")
        assert mt == 1
        assert ct == "application/pdf"

    def test_xlsx(self):
        mt, ct = _detect_media_type("data.xlsx")
        assert mt == 5
        assert "spreadsheet" in ct

    def test_txt(self):
        mt, ct = _detect_media_type("notes.txt")
        assert mt == 13
        assert ct == "text/plain"

    def test_docx(self):
        mt, ct = _detect_media_type("doc.docx")
        assert mt == 3

    def test_unknown_fallback(self):
        mt, ct = _detect_media_type("file.xyz")
        assert mt == 5  # fallback
        assert ct == "application/octet-stream"

    def test_no_extension(self):
        mt, ct = _detect_media_type("README")
        assert mt == 5  # fallback
        assert ct == "application/octet-stream"

    def test_uppercase_extension(self):
        mt, ct = _detect_media_type("DATA.CSV")
        assert mt == 5
        assert ct == "text/csv"

    def test_html_uses_type20_text_html(self):
        # 2026-07-21: HTML must use media_type=20 + content_type='text/html'
        # so IMA backend parses HTML structure and indexes for search.
        # Earlier combinations (type=13 + text/plain, or type=13 + text/html)
        # succeed at create_media API but the record is never indexed —
        # search_knowledge returns 0 hits.
        # Source of truth: /root/code/openclaw-workspace/skills/ima/
        #   knowledge-base/scripts/preflight-check.cjs
        # (which matches what IMA UI does).
        mt, ct = _detect_media_type("report.html")
        assert mt == 20
        assert ct == "text/html"

    def test_htm_uses_type20_text_html(self):
        mt, ct = _detect_media_type("page.htm")
        assert mt == 20
        assert ct == "text/html"

    def test_html_uppercase(self):
        # .HTML extension must also resolve to type=20 / text/html
        mt, ct = _detect_media_type("INDEX.HTML")
        assert mt == 20
        assert ct == "text/html"


class TestUploadFileEdgeCases:

    def test_nonexistent_file(self):
        with pytest.raises(FileNotFoundError):
            upload_file("/nonexistent/path.csv", "KB123")

    def test_empty_file(self, tmp_path):
        p = tmp_path / "empty.csv"
        p.write_text("")
        with pytest.raises(ValueError, match="空文件"):
            upload_file(str(p), "KB123")

    def test_csv_too_large(self, tmp_path, monkeypatch):
        # Override MAX_CSV_SIZE to a small value for testing
        import src.xueqiu_analyzer.ima_kb_uploader as mod
        monkeypatch.setattr(mod, "MAX_CSV_SIZE", 10)  # 10 bytes
        p = tmp_path / "large.csv"
        p.write_text("a" * 100)
        with pytest.raises(ValueError, match="过大"):
            upload_file(str(p), "KB123")

    def test_missing_credentials(self, monkeypatch):
        """Should raise error when IMA credentials are not configured."""
        import src.xueqiu_analyzer.ima_kb_uploader as mod
        monkeypatch.setattr(mod, "_get_ima_credentials", lambda: ("", ""))
        p = Path("/tmp/test_upload.csv")
        if p.exists():
            p.unlink()
        p.write_text("col1,col2\nv1,v2")
        with pytest.raises(RuntimeError, match="凭证"):
            upload_file(str(p), "KB123")


class TestUploadCsvSet:

    def test_empty_input(self):
        result = upload_csv_set({}, "KB123")
        assert result == {"success": [], "failed": {}}

    def test_missing_files_returned_in_failed(self):
        """Missing files should appear in failed dict (not raise)."""
        csv_files = {"discussions": "/nonexistent/d.csv"}
        result = upload_csv_set(csv_files, "KB123")
        assert result["success"] == []
        assert "discussions" in result["failed"]

    def test_list_kb(self, monkeypatch):
        """list_knowledge_bases parses the payload into id/name pairs.

        This used to call the live IMA OpenAPI: it only ever passed on machines
        with ~/.config/ima/ credentials present, and failed in CI. Mocking _api
        turns it into an actual unit test of the parsing logic.
        """
        import src.xueqiu_analyzer.ima_kb_uploader as mod
        monkeypatch.setattr(mod, "_api", lambda path, body: {
            "code": 0,
            "data": {
                "addable_knowledge_base_list": [
                    {"id": "KB1", "name": "研报库"},
                    {"id": "KB2", "name": "笔记库"},
                ],
                "is_end": True,
            },
        })

        assert mod.list_knowledge_bases() == [
            {"id": "KB1", "name": "研报库"},
            {"id": "KB2", "name": "笔记库"},
        ]

    def test_list_kb_paginates_until_is_end(self, monkeypatch):
        """Pagination must follow next_cursor until is_end."""
        import src.xueqiu_analyzer.ima_kb_uploader as mod
        pages = [
            {"code": 0, "data": {"addable_knowledge_base_list": [{"id": "KB1", "name": "a"}],
                                 "is_end": False, "next_cursor": "c1"}},
            {"code": 0, "data": {"addable_knowledge_base_list": [{"id": "KB2", "name": "b"}],
                                 "is_end": True}},
        ]
        calls = []

        def fake_api(path, body):
            calls.append(body)
            return pages[len(calls) - 1]

        monkeypatch.setattr(mod, "_api", fake_api)

        assert mod.list_knowledge_bases() == [
            {"id": "KB1", "name": "a"},
            {"id": "KB2", "name": "b"},
        ]
        assert calls == [{"cursor": "", "limit": 50}, {"cursor": "c1", "limit": 50}]

    def test_list_kb_raises_on_api_error(self, monkeypatch):
        """Non-zero code must raise rather than silently return an empty list."""
        import src.xueqiu_analyzer.ima_kb_uploader as mod
        monkeypatch.setattr(
            mod, "_api", lambda path, body: {"code": 110021, "message": "rate limited"}
        )

        with pytest.raises(RuntimeError, match="获取知识库列表失败"):
            mod.list_knowledge_bases()


class TestApiOnce:
    def test_returns_parsed_json_without_retry(self, monkeypatch):
        calls = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"code": 0, "data": {"ok": true}}'

        def fake_urlopen(req, context=None, timeout=30):
            calls.append(req)
            return FakeResponse()

        monkeypatch.setattr(mod, "_get_ima_credentials", lambda: ("cid", "key"))
        monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)

        assert _api_once("/openapi/test", {"a": 1}) == {
            "code": 0,
            "data": {"ok": True},
        }
        assert len(calls) == 1

    def test_http_error_raises_immediately_no_retry(self, monkeypatch):
        calls = []

        def fake_urlopen(req, context=None, timeout=30):
            calls.append(req)
            raise urllib.error.HTTPError(
                "https://ima.qq.com/x", 500, "boom", {}, None
            )

        monkeypatch.setattr(mod, "_get_ima_credentials", lambda: ("cid", "key"))
        monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)

        with pytest.raises(RuntimeError, match="IMA HTTP 500"):
            _api_once("/openapi/test", {"a": 1})
        assert len(calls) == 1

    def test_missing_credentials_raises(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_ima_credentials", lambda: ("", ""))
        with pytest.raises(RuntimeError, match="凭证"):
            _api_once("/openapi/test", {"a": 1})


class TestStrictUpload:
    @pytest.fixture
    def strict_file(self, tmp_path):
        p = tmp_path / "article.txt"
        p.write_text("标题\n需要上传的正文内容", encoding="utf-8")
        return p

    @pytest.fixture
    def strict_env(self, tmp_path, monkeypatch):
        script = tmp_path / "cos-upload.cjs"
        script.write_text("// stub", encoding="utf-8")
        monkeypatch.setattr(mod, "COS_UPLOAD_SCRIPT", str(script))
        proc_calls = []

        def fake_run(cmd, **kwargs):
            proc_calls.append((cmd, kwargs))
            return SimpleNamespace(returncode=0, stdout="Upload successful", stderr="")

        monkeypatch.setattr(mod.subprocess, "run", fake_run)
        return proc_calls

    @staticmethod
    def _ok_check(body=None):
        return {
            "code": 0,
            "data": {
                "results": [
                    {"name": "article", "is_repeated": False},
                ]
            },
        }

    @staticmethod
    def _ok_create(body=None, media_id="mid_strict_001"):
        return {
            "code": 0,
            "data": {
                "media_id": media_id,
                "cos_credential": {
                    "secret_id": "sid",
                    "secret_key": "skey",
                    "token": "tok",
                    "bucket_name": "bucket",
                    "region": "ap-gz",
                    "cos_key": "key/path",
                },
            },
        }

    @staticmethod
    def _ok_add(body=None):
        return {"code": 0, "data": {"media_id": "mid_strict_001"}}

    def _api(self, *, check=None, create=None, add=None, raise_on=None):
        handlers = {
            "/openapi/wiki/v1/check_repeated_names": (
                self._ok_check if check is None else check
            ),
            "/openapi/wiki/v1/create_media": (
                self._ok_create if create is None else create
            ),
            "/openapi/wiki/v1/add_knowledge": self._ok_add if add is None else add,
        }
        calls = []
        raise_on = raise_on or {}

        def api(path, body, timeout=30):
            calls.append((path, body))
            if path in raise_on:
                raise raise_on[path]
            handler = handlers[path]
            return handler(body) if callable(handler) else handler

        return api, calls

    def test_success_uses_explicit_same_kb_nonempty_folder_and_single_writes(
        self, strict_file, strict_env
    ):
        api, calls = self._api()
        media_id = upload_file_strict(
            str(strict_file),
            "kb_001",
            "folder_001",
            title="[测试] 标题",
            api=api,
        )

        assert media_id == "mid_strict_001"
        assert [p for p, _ in calls] == [
            "/openapi/wiki/v1/check_repeated_names",
            "/openapi/wiki/v1/create_media",
            "/openapi/wiki/v1/add_knowledge",
        ]
        check_body = calls[0][1]
        add_body = calls[2][1]
        assert check_body["knowledge_base_id"] == "kb_001"
        assert check_body["folder_id"] == "folder_001"
        assert check_body["params"][0]["name"] == "[测试] 标题"
        assert add_body["knowledge_base_id"] == "kb_001"
        assert add_body["folder_id"] == "folder_001"
        assert add_body["title"] == "[测试] 标题"
        assert len(strict_env) == 1

    @pytest.mark.parametrize(
        "kb_id,folder_id",
        [
            ("", "folder_001"),
            ("   ", "folder_001"),
            ("kb_001", None),
            ("kb_001", ""),
            ("kb_001", "   "),
        ],
    )
    def test_rejects_missing_ids_before_any_api_or_cos(
        self, strict_file, strict_env, kb_id, folder_id
    ):
        api, calls = self._api()
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), kb_id, folder_id, api=api)
        assert exc.value.reason == "invalid_argument"
        assert calls == []
        assert strict_env == []

    def test_missing_cos_script_fails_before_check(
        self, strict_file, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(mod, "COS_UPLOAD_SCRIPT", str(tmp_path / "missing.cjs"))
        api, calls = self._api()
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == "cos_script_missing"
        assert calls == []

    def test_duplicate_check_exception_aborts_before_create(
        self, strict_file, strict_env
    ):
        api, calls = self._api(
            raise_on={
                "/openapi/wiki/v1/check_repeated_names": RuntimeError("network down")
            }
        )
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == "duplicate_check_error"
        assert exc.value.stage == "check"
        assert exc.value.ambiguous is False
        assert [p for p, _ in calls] == [
            "/openapi/wiki/v1/check_repeated_names",
        ]
        assert strict_env == []

    @pytest.mark.parametrize(
        "check_response,expected_reason",
        [
            ({"code": 1, "msg": "denied"}, "duplicate_check_failed"),
            (
                {"code": False, "data": {"results": [{"is_repeated": False}]}},
                "duplicate_check_invalid",
            ),
            (
                {"code": "0", "data": {"results": [{"is_repeated": False}]}},
                "duplicate_check_invalid",
            ),
            (
                {"code": 0.0, "data": {"results": [{"is_repeated": False}]}},
                "duplicate_check_invalid",
            ),
            ({"code": 0}, "duplicate_check_invalid"),
            ({"code": 0, "data": {}}, "duplicate_check_incomplete"),
            ({"code": 0, "data": {"results": []}}, "duplicate_check_incomplete"),
            (
                {"code": 0, "data": {"results": [{"is_repeated": "false"}]}},
                "duplicate_check_incomplete",
            ),
            (
                {"code": 0, "data": {"results": [{"is_repeated": True}]}},
                "duplicate_found",
            ),
            (
                {
                    "code": 0,
                    "data": {
                        "results": [
                            {"is_repeated": False},
                            {"is_repeated": False},
                        ]
                    },
                },
                "duplicate_check_incomplete",
            ),
        ],
    )
    def test_duplicate_check_must_be_explicit_success(
        self, strict_file, strict_env, check_response, expected_reason
    ):
        api, calls = self._api(check=check_response)
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == expected_reason
        assert [p for p, _ in calls] == [
            "/openapi/wiki/v1/check_repeated_names",
        ]
        assert strict_env == []

    @pytest.mark.parametrize(
        "create_response",
        [
            {},
            {"msg": "missing code"},
            {"code": None},
            {"code": "0"},
            {"code": True},
        ],
    )
    def test_create_response_missing_or_invalid_code_is_ambiguous(
        self, strict_file, strict_env, create_response
    ):
        api, calls = self._api(create=create_response)
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == "create_media_invalid"
        assert exc.value.stage == "create"
        assert exc.value.ambiguous is True
        assert [p for p, _ in calls] == [
            "/openapi/wiki/v1/check_repeated_names",
            "/openapi/wiki/v1/create_media",
        ]
        assert strict_env == []

    def test_create_failure_or_incomplete_aborts_before_cos_and_add(
        self, strict_file, strict_env
    ):
        api, calls = self._api(create={"code": 110001, "msg": "create rejected"})
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == "create_media_failed"
        assert exc.value.ambiguous is False
        assert [p for p, _ in calls] == [
            "/openapi/wiki/v1/check_repeated_names",
            "/openapi/wiki/v1/create_media",
        ]
        assert strict_env == []

        api, calls = self._api(
            raise_on={"/openapi/wiki/v1/create_media": RuntimeError("timeout")}
        )
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == "create_media_error"
        assert exc.value.ambiguous is True
        assert [p for p, _ in calls] == [
            "/openapi/wiki/v1/check_repeated_names",
            "/openapi/wiki/v1/create_media",
        ]
        assert strict_env == []

        api, calls = self._api(
            create={"code": 0, "data": {"media_id": "mid_only", "cos_credential": {}}}
        )
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == "create_media_incomplete"
        assert exc.value.ambiguous is True
        assert exc.value.media_id == "mid_only"
        assert [p for p, _ in calls] == [
            "/openapi/wiki/v1/check_repeated_names",
            "/openapi/wiki/v1/create_media",
        ]
        assert strict_env == []

    def test_cos_failure_or_timeout_aborts_before_add(
        self, strict_file, strict_env, tmp_path, monkeypatch
    ):
        api, calls = self._api()

        def fail_run(cmd, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="upload failed")

        monkeypatch.setattr(mod.subprocess, "run", fail_run)
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == "cos_upload_failed"
        assert exc.value.ambiguous is True
        assert exc.value.media_id == "mid_strict_001"
        assert [p for p, _ in calls] == [
            "/openapi/wiki/v1/check_repeated_names",
            "/openapi/wiki/v1/create_media",
        ]

        def timeout_run(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, 120)

        monkeypatch.setattr(mod.subprocess, "run", timeout_run)
        api, calls = self._api()
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == "cos_upload_timeout"
        assert exc.value.ambiguous is True
        assert exc.value.media_id == "mid_strict_001"
        assert len(calls) == 2

    @pytest.mark.parametrize(
        "stdout",
        [
            "Upload unsuccessful (HTTP 200)",
            "not successful",
            "failed: successful-looking message",
        ],
    )
    def test_cos_unsuccessful_or_negated_output_does_not_pass_rc0(
        self, strict_file, strict_env, monkeypatch, stdout
    ):
        api, calls = self._api()
        monkeypatch.setattr(
            mod.subprocess,
            "run",
            lambda *args, **kwargs: SimpleNamespace(
                returncode=0, stdout=stdout, stderr=""
            ),
        )
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == "cos_upload_failed"
        assert exc.value.ambiguous is True
        assert exc.value.media_id == "mid_strict_001"
        assert [p for p, _ in calls] == [
            "/openapi/wiki/v1/check_repeated_names",
            "/openapi/wiki/v1/create_media",
        ]

    def test_add_failure_stops_after_single_add_attempt(self, strict_file, strict_env):
        api, calls = self._api(
            raise_on={"/openapi/wiki/v1/add_knowledge": RuntimeError("add timeout")}
        )
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == "add_knowledge_error"
        assert exc.value.ambiguous is True
        assert exc.value.media_id == "mid_strict_001"
        assert [p for p, _ in calls].count("/openapi/wiki/v1/add_knowledge") == 1

        api, calls = self._api(add={"code": 110001, "msg": "add rejected"})
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == "add_knowledge_failed"
        assert exc.value.ambiguous is True
        assert exc.value.media_id == "mid_strict_001"
        assert len(calls) == 3

    def test_cos_success_but_temp_file_disappears_marks_ambiguous_with_media_id(
        self, strict_file, strict_env, monkeypatch
    ):
        api, calls = self._api()
        cos_runs = []

        def disappearing_run(cmd, **kwargs):
            cos_runs.append(cmd)
            strict_file.unlink(missing_ok=True)
            return SimpleNamespace(returncode=0, stdout="Upload successful", stderr="")

        monkeypatch.setattr(mod.subprocess, "run", disappearing_run)
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == "add_prepare_error"
        assert exc.value.stage == "add"
        assert exc.value.ambiguous is True
        assert exc.value.media_id == "mid_strict_001"
        assert [p for p, _ in calls] == [
            "/openapi/wiki/v1/check_repeated_names",
            "/openapi/wiki/v1/create_media",
        ]
        assert len(cos_runs) == 1

    @pytest.mark.parametrize(
        "add_response,expected_reason",
        [
            ({"code": False}, "add_knowledge_invalid"),
            ({"code": "0"}, "add_knowledge_invalid"),
            ({"msg": "missing code"}, "add_knowledge_invalid"),
            ({"code": None}, "add_knowledge_invalid"),
        ],
    )
    def test_add_response_code_requires_real_zero_int(
        self, strict_file, strict_env, add_response, expected_reason
    ):
        api, calls = self._api(add=add_response)
        with pytest.raises(StrictUploadError) as exc:
            upload_file_strict(str(strict_file), "kb_001", "folder_001", api=api)
        assert exc.value.reason == expected_reason
        assert exc.value.ambiguous is True
        assert exc.value.media_id == "mid_strict_001"
        assert len(calls) == 3

    def test_upload_csv_set_still_uses_default_upload_file(
        self, tmp_path, monkeypatch
    ):
        p = tmp_path / "discussions.csv"
        p.write_text("a,b\n1,2", encoding="utf-8")
        calls = []

        def fake_upload(path, kb_id, folder_id=None, title=None):
            calls.append((path, kb_id, folder_id, title))
            return "mid_default"

        monkeypatch.setattr(mod, "upload_file", fake_upload)
        result = upload_csv_set({"discussions": str(p)}, "kb_default", "folder_default")
        assert result == {"success": ["mid_default"], "failed": {}}
        assert calls == [(str(p), "kb_default", "folder_default", None)]
