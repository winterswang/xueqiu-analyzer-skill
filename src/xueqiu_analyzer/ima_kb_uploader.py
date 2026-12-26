"""
xueqiu-analyzer V3 — IMA 知识库上传模块

将 CSV/PDF 文件上传到 IMA 知识库，支持：
- 4 个 CSV（discussions/articles/news/notices）
- 单个文件上传
- 批量上传
- 知识库列表查询

上传流程: check_repeated_names → create_media → COS upload → add_knowledge

参考: /root/code/unified-downloader/sync_to_ima.py
IMA API: https://ima.qq.com/openapi/wiki/v1/
"""

import json
import logging
import os
import re
import ssl
import subprocess
import time as _time
import urllib.request
import urllib.error
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ── 配置 ────────────────────────────────────────────────────────────────────

_HOME = Path.home()
_IMA_CONFIG_DIR = _HOME / ".config" / "ima"
_CTX = ssl.create_default_context()

# 2026-10-27: 旧写死路径指向已不存在的 ~/.openclaw 服务器布局, 本机
# (Mac) 上每次上传都在 create_media 之后的 COS 步骤才炸 (2026-10-27
# 皇冠新材/微亿智造/东山精密三份招股书实测)。改成候选列表按序探测,
# env 显式指定仍最优先。
_COS_UPLOAD_CANDIDATES = [
    os.environ.get("COS_UPLOAD_SCRIPT"),
    str(_HOME / ".openclaw" / "workspace" / "skills" / "ima" /
        "knowledge-base" / "scripts" / "cos-upload.cjs"),
    str(_HOME / "code" / "claude_code" / "my-agent-skills" / "ima" /
        "knowledge-base" / "scripts" / "cos-upload.cjs"),
    str(_HOME / ".claude" / "skills" / "ima-skill" /
        "knowledge-base" / "scripts" / "cos-upload.cjs"),
]
COS_UPLOAD_SCRIPT = next(
    (p for p in _COS_UPLOAD_CANDIDATES if p and os.path.exists(p)), "")

# 文件大小限制 (media_type=5: Excel/CSV → 10 MB)
MAX_CSV_SIZE = 10 * 1024 * 1024  # 10 MB

# API 重试配置
_MAX_API_RETRIES = 3
_API_RETRY_DELAY = 2.0
_API_RETRYABLE_CODES = (429, 110021)  # 频率限制, 知识库处理中


def _read_credential(filename: str) -> str:
    """从 ~/.config/ima/ 读取凭证文件."""
    path = _IMA_CONFIG_DIR / filename
    if path.exists():
        return path.read_text().strip()
    return ""


def _get_ima_credentials() -> tuple[str, str]:
    """获取 IMA 凭证 (client_id, api_key)."""
    client_id = os.environ.get("IMA_OPENAPI_CLIENTID") or _read_credential("client_id")
    api_key = os.environ.get("IMA_OPENAPI_APIKEY") or _read_credential("api_key")
    return client_id, api_key


def _api(path: str, body: dict, timeout: int = 30) -> dict:
    """调用 IMA OpenAPI（带自动重试）。

    对限频(429/110021)和网络异常自动重试，
    最多 3 次，指数退避(2/4/8s)。
    """
    client_id, api_key = _get_ima_credentials()
    if not client_id or not api_key:
        raise RuntimeError("IMA 凭证未配置。请设置环境变量或 ~/.config/ima/")

    url = f"https://ima.qq.com{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "ima-openapi-clientid": client_id,
        "ima-openapi-apikey": api_key,
        "Content-Type": "application/json; charset=utf-8",
    }

    for attempt in range(_MAX_API_RETRIES + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, context=_CTX, timeout=timeout) as r:
                result = json.loads(r.read().decode("utf-8"))
                code = result.get("code", -1)

                if code in _API_RETRYABLE_CODES and attempt < _MAX_API_RETRIES:
                    wait = _API_RETRY_DELAY ** (attempt + 1)
                    logger.warning(
                        f"IMA API {code} (attempt {attempt+1}/{_MAX_API_RETRIES+1}), "
                        f"{wait:.0f}s 后重试: {result.get('msg', '?')}"
                    )
                    _time.sleep(wait)
                    continue

                return result

        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < _MAX_API_RETRIES:
                wait = _API_RETRY_DELAY ** (attempt + 1)
                logger.warning(
                    f"IMA 网络异常 (attempt {attempt+1}/{_MAX_API_RETRIES+1}): {e}, "
                    f"{wait:.0f}s 后重试"
                )
                _time.sleep(wait)
                continue
            raise RuntimeError(f"IMA API 调用失败: {e}") from e

        except urllib.error.HTTPError as e:
            code = e.code
            if code in {429, 500, 502, 503, 504} and attempt < _MAX_API_RETRIES:
                wait = _API_RETRY_DELAY ** (attempt + 1)
                logger.warning(
                    f"IMA HTTP {code} (attempt {attempt+1}/{_MAX_API_RETRIES+1}), "
                    f"{wait:.0f}s 后重试"
                )
                _time.sleep(wait)
                continue
            raise RuntimeError(f"IMA HTTP {code}: {e}") from e

    raise RuntimeError(f"IMA API 重试耗尽: {path}")


def list_knowledge_bases() -> list[dict]:
    """获取可上传的知识库列表。

    Returns:
        [{"id": ..., "name": ...}, ...]
    """
    all_kbs = []
    cursor = ""
    while True:
        r = _api("/openapi/wiki/v1/get_addable_knowledge_base_list", {
            "cursor": cursor,
            "limit": 50,
        })
        if r.get("code") != 0:
            raise RuntimeError(f"获取知识库列表失败: {r}")
        data = r.get("data", {})
        kbs = data.get("addable_knowledge_base_list", [])
        all_kbs.extend(kbs)
        if data.get("is_end"):
            break
        cursor = data.get("next_cursor", "")
    return [{"id": kb.get("id"), "name": kb.get("name")} for kb in all_kbs]


def _detect_media_type(file_path: str) -> tuple[int, str]:
    """根据文件扩展名检测 media_type 和 content_type."""
    ext = Path(file_path).suffix.lower().lstrip(".")
    if ext == "csv":
        return 5, "text/csv"
    elif ext == "pdf":
        return 1, "application/pdf"
    elif ext in ("xlsx", "xls"):
        return 5, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif ext in ("doc", "docx"):
        return 3, "application/msword"
    elif ext in ("txt", "md"):
        return 13, "text/plain"
    elif ext in ("htm", "html"):
        # HTML web pages: IMA 后端能正确解析 HTML 结构的组合是
        #   media_type=20 (HTML) + content_type='text/html' + file_ext=html
        # type=13 + text/plain 被 IMA 接受 (create_media 200) 但 search 索引查不到
        # (TXT 路径不解析 HTML 结构)。验证：2026-07-21 招股书 KB REF/JMKE。
        return 20, "text/html"
    else:
        return 5, "application/octet-stream"  # fallback


def upload_file(
    file_path: str,
    knowledge_base_id: str,
    folder_id: Optional[str] = None,
    title: Optional[str] = None,
) -> str:
    """上传单个文件到 IMA 知识库。

    Args:
        file_path: 本地文件路径
        knowledge_base_id: IMA 知识库 ID
        folder_id: 目标文件夹 ID（可选，默认根目录）
        title: 文件标题（可选，默认使用文件名）

    Returns:
        media_id

    Raises:
        FileNotFoundError: 文件不存在
        ValueError: 文件过大或空文件
        RuntimeError: API 调用失败
    """
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"文件不存在: {file_path}")

    file_size = path.stat().st_size
    if file_size == 0:
        raise ValueError(f"空文件: {file_path}")
    if file_size > MAX_CSV_SIZE and path.suffix.lower() == ".csv":
        raise ValueError(
            f"CSV 文件过大: {file_size:,} bytes (限制 {MAX_CSV_SIZE:,} bytes)"
        )

    file_name = title or path.name
    media_type, content_type = _detect_media_type(str(path))
    file_ext = path.suffix.lower().lstrip(".")

    logger.info(f"上传 IMA: {path.name} ({file_size:,} bytes) → KB {knowledge_base_id}")

    # Step 1: 检查重名 (optional, non-blocking)
    try:
        r = _api("/openapi/wiki/v1/check_repeated_names", {
            "params": [{"name": file_name, "media_type": media_type}],
            "knowledge_base_id": knowledge_base_id,
            "folder_id": folder_id or "",
        }, timeout=10)
        repeated = r.get("data", {}).get("results", [])
        if repeated and repeated[0].get("is_repeated"):
            logger.warning(f"知识库中已存在同名文件: {file_name}，将覆盖")
    except Exception as e:
        logger.warning(f"重名检查失败（继续上传）: {e}")

    # Step 2: 创建媒体
    r = _api("/openapi/wiki/v1/create_media", {
        "file_name": file_name,
        "file_size": file_size,
        "content_type": content_type,
        "file_ext": file_ext,
        "knowledge_base_id": knowledge_base_id,
    })
    if r.get("code") != 0:
        raise RuntimeError(f"create_media 失败: {r}")

    data = r["data"]
    media_id = data["media_id"]
    cos = data["cos_credential"]

    # Step 3: COS 上传 (via node.js script)
    if not COS_UPLOAD_SCRIPT:
        raise RuntimeError(
            "COS 上传脚本未找到 (候选: "
            + ", ".join(c for c in _COS_UPLOAD_CANDIDATES if c)
            + ")\n请安装 ima-skills 或设置 COS_UPLOAD_SCRIPT 环境变量"
        )

    proc = subprocess.Popen(
        ["node", COS_UPLOAD_SCRIPT,
         "--file", str(path),
         "--secret-id", cos["secret_id"],
         "--secret-key", cos["secret_key"],
         "--token", cos["token"],
         "--bucket", cos["bucket_name"],
         "--region", cos["region"],
         "--cos-key", cos["cos_key"],
         "--content-type", content_type],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    stdout, stderr = proc.communicate()
    if proc.returncode != 0 or "successful" not in stdout.decode().lower():
        err = stderr.decode()[:200] if stderr else stdout.decode()[:200]
        raise RuntimeError(f"COS 上传失败: {err}")

    logger.info(f"COS 上传完成: {file_name}")

    # Step 4: 添加知识
    kb_body = {
        "knowledge_base_id": knowledge_base_id,
        "media_type": media_type,
        "media_id": media_id,
        "title": file_name,
        "file_info": {
            "cos_key": cos["cos_key"],
            "file_name": file_name,
            "file_size": file_size,
            "last_modify_time": int(path.stat().st_mtime),
        },
    }
    if folder_id:
        kb_body["folder_id"] = folder_id

    r = _api("/openapi/wiki/v1/add_knowledge", kb_body)
    if r.get("code") != 0:
        raise RuntimeError(f"add_knowledge 失败: {r}")

    logger.info(f"✅ IMA 入库完成: {file_name} media_id={media_id[:40]}...")
    return media_id


class StrictUploadError(RuntimeError):
    """严格上传失败（fail-closed；写请求不自动重试）。"""

    def __init__(
        self,
        reason: str,
        detail: str = "",
        *,
        stage: str = "",
        media_id: str = "",
        ambiguous: bool = False,
    ) -> None:
        self.reason = reason
        self.stage = stage
        self.media_id = media_id
        self.ambiguous = ambiguous
        message = f"{reason}: {detail}" if detail else reason
        super().__init__(message)


def _api_once(path: str, body: dict, timeout: int = 30) -> dict:
    """单次调用 IMA OpenAPI（不重试，严格上传入口专用）。

    与 ``_api`` 使用相同的凭证与请求格式；任何网络/HTTP 异常立即抛出，
    避免写请求在回执不明时被自动重发。
    """
    client_id, api_key = _get_ima_credentials()
    if not client_id or not api_key:
        raise RuntimeError("IMA 凭证未配置。请设置环境变量或 ~/.config/ima/")

    url = f"https://ima.qq.com{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "ima-openapi-clientid": client_id,
        "ima-openapi-apikey": api_key,
        "Content-Type": "application/json; charset=utf-8",
    }
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, context=_CTX, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"IMA HTTP {e.code}: {e}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RuntimeError(f"IMA API 调用失败: {e}") from e


def _strict_api_call(api, path: str, body: dict, timeout: int) -> dict:
    if api is None:
        return _api_once(path, body, timeout=timeout)
    return api(path, body, timeout=timeout)


def _is_zero_int_code(code) -> bool:
    """严格 code 判定：必须是真整型且等于 0（Python bool 不算整型）。"""
    return isinstance(code, int) and not isinstance(code, bool) and code == 0


def _cos_output_indicates_success(stdout_text: str) -> bool:
    """按词边界判定 COS 成功输出，避免 'unsuccessful' 被 'successful' 子串误放行。"""
    success_re = re.compile(r"(?<![A-Za-z0-9_])successful(?![A-Za-z0-9_])", re.IGNORECASE)
    negative_re = re.compile(
        r"(?<![A-Za-z0-9_])(unsuccessful|not\s+successful|failed|failure|error)"
        r"(?![A-Za-z0-9_])",
        re.IGNORECASE,
    )
    for line in stdout_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if success_re.search(stripped) and not negative_re.search(stripped):
            return True
    return False


def _validate_strict_duplicate_check(res: dict, file_name: str) -> None:
    """校验查重响应：必须显式成功且明确未重复，否则中止。"""
    if not isinstance(res, dict):
        raise StrictUploadError(
            "duplicate_check_invalid", "响应不是 JSON 对象", stage="check"
        )
    code = res.get("code")
    if not isinstance(code, int) or isinstance(code, bool):
        raise StrictUploadError(
            "duplicate_check_invalid",
            f"响应缺少有效整数 code: {code!r}",
            stage="check",
        )
    if code != 0:
        msg = res.get("msg", res.get("message", ""))
        raise StrictUploadError(
            "duplicate_check_failed", f"code={code} msg={msg}", stage="check"
        )
    data = res.get("data")
    if not isinstance(data, dict):
        raise StrictUploadError("duplicate_check_invalid", "缺少 data", stage="check")
    results = data.get("results")
    if not isinstance(results, list) or len(results) != 1:
        raise StrictUploadError(
            "duplicate_check_incomplete", "results 缺失、为空或数量不符", stage="check"
        )
    entry = results[0]
    if not isinstance(entry, dict):
        raise StrictUploadError(
            "duplicate_check_invalid", "results 条目格式异常", stage="check"
        )
    is_repeated = entry.get("is_repeated")
    if not isinstance(is_repeated, bool):
        raise StrictUploadError(
            "duplicate_check_incomplete", "缺少显式 is_repeated 标记", stage="check"
        )
    if is_repeated:
        raise StrictUploadError(
            "duplicate_found", f"目标夹已存在同名: {file_name}", stage="check"
        )


def upload_file_strict(
    file_path: str,
    knowledge_base_id: str,
    folder_id: Optional[str],
    title: Optional[str] = None,
    *,
    api=None,
    cos_upload_timeout: int = 120,
) -> str:
    """严格上传单个文件到指定 IMA 知识库文件夹（fail-closed）。

    与 ``upload_file`` 的差异：
    - 必须显式提供非空 ``knowledge_base_id`` 与 ``folder_id``（禁止回退根目录）
    - 写请求与查重均只调用一次（不自动重试）
    - 查重必须显式完整成功且未重复，才允许进入 create_media / COS / add_knowledge
    - 任何阶段失败立即中止，不吞错；异常携带失败阶段与已生成 media_id（若有）

    Returns:
        media_id（仅当查重、创建、COS、add_knowledge 全部成功）

    Raises:
        StrictUploadError: 严格上传任一阶段失败
        FileNotFoundError / ValueError: 本地文件校验失败
    """
    if not isinstance(knowledge_base_id, str) or not knowledge_base_id.strip():
        raise StrictUploadError(
            "invalid_argument", "knowledge_base_id 不能为空", stage="validate"
        )
    if not isinstance(folder_id, str) or not folder_id.strip():
        raise StrictUploadError(
            "invalid_argument",
            "folder_id 不能为空（禁止回退根目录）",
            stage="validate",
        )
    knowledge_base_id = knowledge_base_id.strip()
    folder_id = folder_id.strip()

    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"文件不存在: {file_path}")

    path_stat = path.stat()
    file_size = path_stat.st_size
    file_mtime = int(path_stat.st_mtime)
    if file_size == 0:
        raise ValueError(f"空文件: {file_path}")
    if file_size > MAX_CSV_SIZE and path.suffix.lower() == ".csv":
        raise ValueError(
            f"CSV 文件过大: {file_size:,} bytes (限制 {MAX_CSV_SIZE:,} bytes)"
        )

    file_name = title or path.name
    media_type, content_type = _detect_media_type(str(path))
    file_ext = path.suffix.lower().lstrip(".")

    # 预检 COS 脚本：缺失时在任何写请求之前失败，避免产生孤儿 media。
    if not COS_UPLOAD_SCRIPT or not Path(COS_UPLOAD_SCRIPT).is_file():
        raise StrictUploadError(
            "cos_script_missing",
            f"COS 上传脚本未找到: {COS_UPLOAD_SCRIPT or '(empty)'}",
            stage="preflight",
        )

    logger.info(
        f"严格上传 IMA: {path.name} ({file_size:,} bytes) → "
        f"KB {knowledge_base_id} / folder {folder_id}"
    )

    # Step 1: 唯一权威查重（显式成功 + 明确未重复，失败即中止）
    check_body = {
        "params": [{"name": file_name, "media_type": media_type}],
        "knowledge_base_id": knowledge_base_id,
        "folder_id": folder_id,
    }
    try:
        check_res = _strict_api_call(
            api,
            "/openapi/wiki/v1/check_repeated_names",
            check_body,
            timeout=10,
        )
    except StrictUploadError:
        raise
    except Exception as e:
        raise StrictUploadError(
            "duplicate_check_error", str(e), stage="check"
        ) from e
    _validate_strict_duplicate_check(check_res, file_name)

    # Step 2: create_media（写请求不重试）
    create_body = {
        "file_name": file_name,
        "file_size": file_size,
        "content_type": content_type,
        "file_ext": file_ext,
        "knowledge_base_id": knowledge_base_id,
    }
    try:
        create_res = _strict_api_call(
            api, "/openapi/wiki/v1/create_media", create_body, timeout=30
        )
    except Exception as e:
        raise StrictUploadError(
            "create_media_error", str(e), stage="create", ambiguous=True
        ) from e
    if not isinstance(create_res, dict):
        raise StrictUploadError(
            "create_media_invalid", "响应不是 JSON 对象", stage="create", ambiguous=True
        )
    create_code = create_res.get("code")
    if not isinstance(create_code, int) or isinstance(create_code, bool):
        raise StrictUploadError(
            "create_media_invalid",
            f"响应缺少有效 code: {create_code!r}（create 已发出，回执不明）",
            stage="create",
            ambiguous=True,
        )
    if not _is_zero_int_code(create_code):
        msg = create_res.get("msg", create_res.get("message", ""))
        raise StrictUploadError(
            "create_media_failed",
            f"code={create_code} msg={msg}",
            stage="create",
            ambiguous=False,
        )
    data = create_res.get("data")
    if not isinstance(data, dict):
        raise StrictUploadError(
            "create_media_incomplete", "缺少 data", stage="create", ambiguous=True
        )
    media_id_raw = data.get("media_id")
    media_id = media_id_raw if isinstance(media_id_raw, str) else ""
    cos = data.get("cos_credential")
    required_cos_keys = (
        "secret_id",
        "secret_key",
        "token",
        "bucket_name",
        "region",
        "cos_key",
    )
    if (
        not media_id
        or not isinstance(cos, dict)
        or any(not cos.get(k) for k in required_cos_keys)
    ):
        raise StrictUploadError(
            "create_media_incomplete",
            "缺少 media_id 或 cos_credential",
            stage="create",
            media_id=media_id,
            ambiguous=True,
        )

    # Step 3: COS 上传（单次，不重试；失败/超时立即中止，不调 add_knowledge）
    if not COS_UPLOAD_SCRIPT or not Path(COS_UPLOAD_SCRIPT).is_file():
        raise StrictUploadError(
            "cos_script_missing",
            f"COS 上传脚本未找到: {COS_UPLOAD_SCRIPT or '(empty)'}",
            stage="cos",
            media_id=media_id,
            ambiguous=True,
        )
    cos_cmd = [
        "node",
        str(COS_UPLOAD_SCRIPT),
        "--file",
        str(path),
        "--secret-id",
        str(cos["secret_id"]),
        "--secret-key",
        str(cos["secret_key"]),
        "--token",
        str(cos["token"]),
        "--bucket",
        str(cos["bucket_name"]),
        "--region",
        str(cos["region"]),
        "--cos-key",
        str(cos["cos_key"]),
        "--content-type",
        content_type,
    ]
    try:
        proc = subprocess.run(
            cos_cmd,
            capture_output=True,
            text=True,
            timeout=cos_upload_timeout,
        )
    except subprocess.TimeoutExpired as e:
        raise StrictUploadError(
            "cos_upload_timeout",
            f"超时 {cos_upload_timeout}s",
            stage="cos",
            media_id=media_id,
            ambiguous=True,
        ) from e
    except Exception as e:
        raise StrictUploadError(
            "cos_upload_error",
            str(e),
            stage="cos",
            media_id=media_id,
            ambiguous=True,
        ) from e
    stdout_text = proc.stdout or ""
    if proc.returncode != 0 or not _cos_output_indicates_success(stdout_text):
        err_text = (proc.stderr or stdout_text or "").strip()[:200]
        raise StrictUploadError(
            "cos_upload_failed",
            f"exit={proc.returncode} {err_text}",
            stage="cos",
            media_id=media_id,
            ambiguous=True,
        )

    # Step 4: add_knowledge（写请求不重试；显式传入同一非空 folder_id）
    if not folder_id:
        raise StrictUploadError(
            "invalid_argument",
            "folder_id 不能为空（禁止回退根目录）",
            stage="add",
            media_id=media_id,
            ambiguous=True,
        )
    # COS 已完成，临时文件若已消失必须包装为带 media_id 的 ambiguous 错误，
    # 绝不能让裸 FileNotFoundError 让上层按普通可重试失败重复 create/COS。
    try:
        path.stat()
    except OSError as e:
        raise StrictUploadError(
            "add_prepare_error",
            f"临时文件已不可访问（COS 已成功）: {e}",
            stage="add",
            media_id=media_id,
            ambiguous=True,
        ) from e
    kb_body = {
        "knowledge_base_id": knowledge_base_id,
        "media_type": media_type,
        "media_id": media_id,
        "title": file_name,
        "folder_id": folder_id,
        "file_info": {
            "cos_key": cos["cos_key"],
            "file_name": file_name,
            "file_size": file_size,
            "last_modify_time": file_mtime,
        },
    }
    try:
        add_res = _strict_api_call(
            api, "/openapi/wiki/v1/add_knowledge", kb_body, timeout=30
        )
    except Exception as e:
        raise StrictUploadError(
            "add_knowledge_error",
            str(e),
            stage="add",
            media_id=media_id,
            ambiguous=True,
        ) from e
    if not isinstance(add_res, dict):
        raise StrictUploadError(
            "add_knowledge_invalid",
            "响应不是 JSON 对象",
            stage="add",
            media_id=media_id,
            ambiguous=True,
        )
    add_code = add_res.get("code")
    if not isinstance(add_code, int) or isinstance(add_code, bool):
        raise StrictUploadError(
            "add_knowledge_invalid",
            f"响应缺少有效整数 code: {add_code!r}",
            stage="add",
            media_id=media_id,
            ambiguous=True,
        )
    if not _is_zero_int_code(add_code):
        msg = add_res.get("msg", add_res.get("message", ""))
        raise StrictUploadError(
            "add_knowledge_failed",
            f"code={add_code} msg={msg}",
            stage="add",
            media_id=media_id,
            ambiguous=True,
        )

    logger.info(f"✅ IMA 严格入库完成: {file_name} media_id={media_id[:40]}...")
    return media_id


def upload_csv_set(
    csv_files: dict,
    knowledge_base_id: str,
    folder_id: Optional[str] = None,
) -> dict:
    """批量上传 CSV 文件到 IMA 知识库。

    Args:
        csv_files: export_csv() 返回的 {type: path} 字典
        knowledge_base_id: IMA 知识库 ID
        folder_id: 目标文件夹 ID

    Returns:
        {'success': [media_id, ...], 'failed': {'type': error, ...}}
        即使部分失败也返回结果（不抛异常）
    """
    if not csv_files:
        logger.warning("没有 CSV 文件可上传")
        return {"success": [], "failed": {}}

    success = []
    failed = {}

    for csv_type in ["discussions", "articles", "news", "notices"]:
        path_str = csv_files.get(csv_type)
        if not path_str:
            continue
        try:
            mid = upload_file(path_str, knowledge_base_id, folder_id)
            success.append(mid)
        except Exception as e:
            logger.error(f"上传失败 {csv_type}: {e}")
            failed[csv_type] = str(e)

    return {"success": success, "failed": failed}
