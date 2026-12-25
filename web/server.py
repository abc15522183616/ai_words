"""FastAPI 后端：导词、词库、Prompt 工坊、设置与静态工作台。"""

from __future__ import annotations

import mimetypes
import sys
import uuid
from collections.abc import Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import (
    Body,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from starlette.concurrency import run_in_threadpool

from core import config, db, llm_client
from desktop import win_utils

WEB_DIR = Path(__file__).resolve().parent
STATIC_DIR = WEB_DIR / "static"
MAX_IMPORT_BYTES = 10 * 1024 * 1024
WORD_IMPORT_SUFFIXES = {".txt", ".csv"}


class PreviewWordInput(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    word: str = Field(min_length=1)
    meaning: str = Field(min_length=1)
    importance: int = Field(default=3, ge=1, le=5, strict=True)
    reason: str = ""
    ai_reason: str | None = None


_PREVIEW_WORD_LIST = TypeAdapter(list[PreviewWordInput])


class WordPatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    meaning: str | None = Field(default=None, min_length=1)
    importance: int | None = Field(default=None, ge=1, le=5, strict=True)
    is_stubborn: bool | None = None

    @model_validator(mode="after")
    def _require_an_explicit_value(self) -> "WordPatchInput":
        if not self.model_fields_set:
            raise ValueError("至少提供一个要修改的字段")
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"{field} 不能为 null")
        return self


class WordDeleteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    word_keys: list[str] = Field(min_length=1)


class PromptCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1)
    stage: str = Field(min_length=1)
    content: str = Field(min_length=1)
    make_active: bool = False


class PromptUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1)
    stage: str | None = Field(default=None, min_length=1)
    content: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _require_an_explicit_value(self) -> "PromptUpdateInput":
        if not self.model_fields_set:
            raise ValueError("至少提供一个要修改的字段")
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"{field} 不能为 null")
        return self


class AppSettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    interval: int | None = Field(default=None, ge=1, le=86400)
    unit: Literal["分钟", "秒"] | None = None
    corner: Literal["左上角", "右上角", "左下角", "右下角"] | None = None
    stubborn_threshold: int | None = Field(default=None, ge=1)

    @field_validator("interval", "stubborn_threshold", mode="before")
    @classmethod
    def _reject_bool_integer(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("必须是整数")
        return value

    @model_validator(mode="after")
    def _require_an_explicit_value(self) -> "AppSettingsInput":
        if not self.model_fields_set:
            raise ValueError("至少提供一个设置项")
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"{field} 不能为 null")
        return self


class StartupSettingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class ModelConfigInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    base_url: str = ""
    api_key: str = ""
    model: str = ""
    clear_api_key: bool | None = None


class ModelsSettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vision_model: ModelConfigInput
    sentence_model: ModelConfigInput
    timeout_seconds: int = Field(default=60, ge=1)
    # 顶层布尔值是 sentence_model.clear_api_key 的简写，便于只清除造句模型 Key。
    clear_api_key: bool | None = None

    @field_validator("timeout_seconds", mode="before")
    @classmethod
    def _reject_bool_timeout(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("timeout_seconds 必须是正整数")
        return value


class ConnectionTestInput(BaseModel):
    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    role: Literal["vision", "sentence"]
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    timeout_seconds: float = Field(default=15, gt=0)


def _format_validation_errors(errors: list[dict[str, Any]]) -> str:
    """仅返回字段位置与消息，绝不在响应中回显可能含密钥的原始输入。"""

    parts: list[str] = []
    for error in errors[:5]:
        location = [
            str(part)
            for part in error.get("loc", ())
            if part not in {"body", "query", "path", "header", "cookie"}
        ]
        field = ".".join(location) or "请求参数"
        message = str(error.get("msg", "格式不正确"))
        parts.append(f"{field}：{message}")
    return "请求参数校验失败：" + "；".join(parts)


def _short_error(exc: Exception, limit: int = 500) -> str:
    text = str(exc).strip() or type(exc).__name__
    return text if len(text) <= limit else text[:limit] + "…"


def _with_net_wrong(row: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(row)
    result["net_wrong"] = int(row["wrong"]) - int(row["correct"])
    return result


def _word_stats(rows: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total_words": len(rows),
        "stubborn_words": sum(1 for row in rows if row["is_stubborn"] == 1),
        "total_correct": sum(int(row["correct"]) for row in rows),
        "total_wrong": sum(int(row["wrong"]) for row in rows),
    }


def _public_model_config(model: Mapping[str, Any]) -> dict[str, Any]:
    """只暴露脱敏后的 Key 信息，永远不返回明文 api_key。"""

    raw_key = model.get("api_key", "")
    key_text = raw_key if isinstance(raw_key, str) else ""
    return {
        "base_url": model.get("base_url", ""),
        "model": model.get("model", ""),
        "api_key_masked": config.mask_api_key(key_text),
        "has_api_key": bool(key_text),
    }


def _public_settings(
    db_path: Path | None, config_path: Path | None
) -> dict[str, Any]:
    cfg = config.load_config(config_path)
    auto_start_supported = sys.platform == "win32"
    auto_start = False
    if auto_start_supported:
        try:
            auto_start = bool(win_utils.startup_enabled())
        except OSError:
            auto_start = False
    return {
        "app_settings": db.get_settings(db_path=db_path),
        "models": {
            "vision_model": _public_model_config(cfg["vision_model"]),
            "sentence_model": _public_model_config(cfg["sentence_model"]),
            "timeout_seconds": cfg["timeout_seconds"],
        },
        "auto_start": auto_start,
        "auto_start_supported": auto_start_supported,
    }


def _resolve_prompt_for_extract(
    db_path: Path | None,
    template_id: int | None,
    template_content: str | None,
    stage: str | None,
) -> tuple[str, str]:
    template: dict[str, Any] | None
    if template_id is not None:
        template = db.get_prompt_template(template_id, db_path=db_path)
        if template is None:
            raise HTTPException(status_code=404, detail="Prompt 模板不存在")
    else:
        template = db.get_active_prompt_template(db_path=db_path)

    content = (template_content or "").strip()
    if not content and template is not None:
        content = template["content"]
    stage_value = (stage or "").strip()
    if not stage_value and template is not None:
        stage_value = template["stage"]

    if not content or not stage_value:
        raise HTTPException(
            status_code=400,
            detail="请选择 Prompt 模板，或同时提供 template_content 与 stage",
        )
    return content, stage_value


def _connection_form_values(payload: ConnectionTestInput) -> dict[str, str]:
    values = {
        "base_url": payload.base_url,
        "api_key": payload.api_key,
        "model": payload.model,
    }
    extras = payload.model_extra or {}
    for key in ("config", "model_config", "vision_model", "sentence_model"):
        nested = extras.get(key)
        if not isinstance(nested, Mapping):
            continue
        for field in ("base_url", "api_key", "model"):
            if not values[field]:
                candidate = nested.get(field)
                if isinstance(candidate, str):
                    values[field] = candidate.strip()
        break
    return values


async def _import_words_from_upload(
    upload: UploadFile, db_path: Path | None
) -> dict[str, Any]:
    filename = upload.filename or ""
    suffix = Path(filename).suffix.lower()
    if suffix not in WORD_IMPORT_SUFFIXES:
        await upload.close()
        raise HTTPException(status_code=400, detail="仅支持导入 .txt 或 .csv 文件")

    try:
        raw = await upload.read()
        if len(raw) > MAX_IMPORT_BYTES:
            raise HTTPException(status_code=413, detail="导入文件不能超过 10 MB")

        database_path = db.DEFAULT_DB_PATH if db_path is None else db_path
        upload_dir = database_path.parent
        upload_dir.mkdir(parents=True, exist_ok=True)
        temp_path = upload_dir / f".import-{uuid.uuid4().hex}{suffix}"
        with temp_path.open("xb") as handle:
            handle.write(raw)

        try:
            imported = await run_in_threadpool(
                db.import_legacy_text_file, temp_path, db_path=db_path
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"导入失败：{exc}") from exc
        finally:
            temp_path.unlink(missing_ok=True)
        return {"imported": len(imported)}
    finally:
        await upload.close()


def create_app(
    db_path: str | Path | None = None,
    config_path: str | Path | None = None,
) -> FastAPI:
    """创建隔离的应用实例；测试可分别传入 tmp_path 中的数据库与配置路径。"""

    resolved_db_path = Path(db_path) if db_path is not None else None
    resolved_config_path = Path(config_path) if config_path is not None else None

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # 自定义 db_path 时只查找数据库同级的 progress.json；默认路径沿用根目录迁移。
        legacy_path = (
            resolved_db_path.parent / "progress.json"
            if resolved_db_path is not None
            else None
        )
        db.init_db(
            db_path=resolved_db_path, legacy_progress_path=legacy_path
        )
        config.load_config(resolved_config_path)
        yield

    app = FastAPI(
        title="AI 英语词汇分级与语境记忆工作台",
        version="1.0.0",
        description="本地 Web 工作台：AI 导词、词库与顽固词、Prompt 工坊与设置。",
        lifespan=lifespan,
    )
    app.state.db_path = resolved_db_path
    app.state.config_path = resolved_config_path

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        _: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": _format_validation_errors(list(exc.errors()))},
        )

    @app.get("/", include_in_schema=False)
    def index_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html; charset=utf-8")

    # ------------------------------------------------------------------
    # AI 导词
    # ------------------------------------------------------------------

    @app.post("/api/extract")
    async def extract_endpoint(
        text: str | None = Form(default=None),
        images: list[UploadFile] | None = File(default=None),
        template_id: int | None = Form(default=None),
        template_content: str | None = Form(default=None),
        stage: str | None = Form(default=None),
    ) -> dict[str, Any]:
        effective_content, effective_stage = _resolve_prompt_for_extract(
            resolved_db_path, template_id, template_content, stage
        )

        cleaned_text = text.strip() if isinstance(text, str) else ""
        image_payload: list[tuple[bytes, str]] = []
        for upload in images or []:
            filename = upload.filename or "图片"
            content_type = (upload.content_type or "").split(";")[0].strip().lower()
            if not content_type.startswith("image/"):
                content_type = (mimetypes.guess_type(filename)[0] or "").lower()
            raw = await upload.read()
            await upload.close()
            if not content_type.startswith("image/"):
                raise HTTPException(
                    status_code=400,
                    detail=f"无法识别图片类型：{filename}",
                )
            image_payload.append((raw, content_type))

        if not cleaned_text and not image_payload:
            raise HTTPException(status_code=400, detail="请至少提供文本或一张图片")

        try:
            return await run_in_threadpool(
                llm_client.extract_words,
                text=cleaned_text or None,
                images=image_payload or None,
                template_content=effective_content,
                stage=effective_stage,
                config_path=resolved_config_path,
            )
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_short_error(exc)) from exc
        except llm_client.LLMResponseError as exc:
            raise HTTPException(
                status_code=502, detail=f"模型返回内容解析失败：{_short_error(exc)}"
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"模型服务调用失败：{_short_error(exc)}"
            ) from exc

    # ------------------------------------------------------------------
    # 词库与顽固词
    # ------------------------------------------------------------------

    @app.get("/api/words")
    def list_words_endpoint(
        search: str | None = Query(default=None),
        importance: int | None = Query(default=None, ge=1, le=5),
        only_wrong: bool = Query(default=False),
        only_stubborn: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            rows = db.list_words(
                search=search,
                importance=importance,
                only_wrong=only_wrong,
                only_stubborn=only_stubborn,
                db_path=resolved_db_path,
            )
            has_filter = (
                bool(search and search.strip())
                or importance is not None
                or only_wrong
                or only_stubborn
            )
            all_rows = rows if not has_filter else db.list_words(db_path=resolved_db_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_short_error(exc)) from exc
        return {
            "items": [_with_net_wrong(row) for row in rows],
            "stats": _word_stats(all_rows),
        }

    @app.post("/api/words/batch")
    def batch_upsert_words_endpoint(payload: Any = Body(...)) -> dict[str, Any]:
        raw_items = payload.get("items") if isinstance(payload, dict) else payload
        if not isinstance(raw_items, list):
            raise HTTPException(
                status_code=422,
                detail="请求体必须是词条数组，或包含 items 数组的对象",
            )
        try:
            parsed = _PREVIEW_WORD_LIST.validate_python(raw_items)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=_format_validation_errors(list(exc.errors())),
            ) from exc

        items = [
            {
                "word": item.word,
                "meaning": item.meaning,
                "importance": item.importance,
                "ai_reason": (
                    item.ai_reason if item.ai_reason is not None else item.reason
                ),
            }
            for item in parsed
        ]
        try:
            saved = db.upsert_words(items, db_path=resolved_db_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_short_error(exc)) from exc
        return {"items": saved, "count": len(saved)}

    @app.post("/api/words/import-file")
    async def import_words_endpoint(
        file: UploadFile = File(...),
    ) -> dict[str, Any]:
        return await _import_words_from_upload(file, resolved_db_path)

    @app.patch("/api/words/{word_key:path}")
    def patch_word_endpoint(
        word_key: str, payload: WordPatchInput
    ) -> dict[str, Any]:
        try:
            existing = db.get_word(word_key, db_path=resolved_db_path)
            if existing is None:
                raise HTTPException(status_code=404, detail="词条不存在")
            changes = payload.model_dump(exclude_unset=True)
            updated = existing
            if "meaning" in changes or "importance" in changes:
                updated = db.update_word(
                    existing["word_key"],
                    meaning=changes.get("meaning"),
                    importance=changes.get("importance"),
                    db_path=resolved_db_path,
                )
            if "is_stubborn" in changes:
                updated = db.set_stubborn(
                    existing["word_key"],
                    changes["is_stubborn"],
                    db_path=resolved_db_path,
                )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="词条不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_short_error(exc)) from exc
        return _with_net_wrong(updated)

    @app.post("/api/words/delete")
    def delete_words_endpoint(payload: WordDeleteInput) -> dict[str, Any]:
        try:
            deleted = db.delete_words(payload.word_keys, db_path=resolved_db_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_short_error(exc)) from exc
        return {"deleted": deleted}

    @app.post("/api/words/{word_key:path}/generate-sentence")
    async def generate_sentence_endpoint(word_key: str) -> dict[str, Any]:
        existing = db.get_word(word_key, db_path=resolved_db_path)
        if existing is None:
            raise HTTPException(status_code=404, detail="词条不存在")

        try:
            ok, result = await run_in_threadpool(
                llm_client.generate_sentence_for_word,
                existing["word_key"],
                db_path=resolved_db_path,
                config_path=resolved_config_path,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"例句生成失败：{_short_error(exc)}"
            ) from exc

        if not ok or not isinstance(result, dict):
            raise HTTPException(status_code=502, detail=f"例句生成失败：{result}")
        return _with_net_wrong(result)

    # ------------------------------------------------------------------
    # Prompt 工坊
    # ------------------------------------------------------------------

    @app.get("/api/prompts")
    def list_prompts_endpoint() -> dict[str, Any]:
        templates = db.list_prompt_templates(db_path=resolved_db_path)
        active_id = next(
            (item["id"] for item in templates if item["is_active"] == 1), None
        )
        return {"items": templates, "active_id": active_id}

    @app.post("/api/prompts")
    def create_prompt_endpoint(payload: PromptCreateInput) -> dict[str, Any]:
        try:
            return db.create_prompt_template(
                payload.name,
                payload.stage,
                payload.content,
                make_active=payload.make_active,
                db_path=resolved_db_path,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_short_error(exc)) from exc

    @app.put("/api/prompts/{template_id}")
    def update_prompt_endpoint(
        template_id: int, payload: PromptUpdateInput
    ) -> dict[str, Any]:
        try:
            return db.update_prompt_template(
                template_id,
                **payload.model_dump(exclude_unset=True),
                db_path=resolved_db_path,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Prompt 模板不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_short_error(exc)) from exc

    @app.post("/api/prompts/{template_id}/activate")
    def activate_prompt_endpoint(template_id: int) -> dict[str, Any]:
        try:
            return db.set_active_prompt_template(template_id, db_path=resolved_db_path)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Prompt 模板不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_short_error(exc)) from exc

    @app.post("/api/prompts/{template_id}/reset")
    def reset_prompt_endpoint(template_id: int) -> dict[str, Any]:
        try:
            return db.restore_builtin_template(template_id, db_path=resolved_db_path)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Prompt 模板不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_short_error(exc)) from exc

    @app.delete("/api/prompts/{template_id}")
    def delete_prompt_endpoint(template_id: int) -> dict[str, Any]:
        try:
            deleted = db.delete_prompt_template(template_id, db_path=resolved_db_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_short_error(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail="Prompt 模板不存在")
        return {"deleted": True}

    # ------------------------------------------------------------------
    # 设置与模型连通性
    # ------------------------------------------------------------------

    @app.get("/api/settings")
    def get_settings_endpoint() -> dict[str, Any]:
        return _public_settings(resolved_db_path, resolved_config_path)

    @app.put("/api/settings/app")
    def update_app_settings_endpoint(
        payload: AppSettingsInput,
    ) -> dict[str, Any]:
        try:
            db.update_settings(
                payload.model_dump(exclude_unset=True), db_path=resolved_db_path
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_short_error(exc)) from exc
        return _public_settings(resolved_db_path, resolved_config_path)

    @app.put("/api/settings/startup")
    def update_startup_setting_endpoint(
        payload: StartupSettingInput,
    ) -> dict[str, Any]:
        if sys.platform != "win32":
            raise HTTPException(
                status_code=400, detail="Windows 开机自启仅支持 Windows 系统"
            )
        try:
            win_utils.set_startup(payload.enabled)
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"设置开机自启失败：{_short_error(exc)}",
            ) from exc
        return _public_settings(resolved_db_path, resolved_config_path)

    @app.put("/api/settings/models")
    def update_model_settings_endpoint(
        payload: ModelsSettingsInput,
    ) -> dict[str, Any]:
        try:
            current = config.load_config(resolved_config_path)
            vision_input = payload.vision_model
            sentence_input = payload.sentence_model

            vision_key = (
                ""
                if vision_input.clear_api_key is True
                else (
                    vision_input.api_key
                    or current["vision_model"]["api_key"]
                )
            )

            sentence_should_clear = (
                sentence_input.clear_api_key
                if sentence_input.clear_api_key is not None
                else bool(payload.clear_api_key)
            )
            sentence_fields_empty = not (
                sentence_input.base_url
                or sentence_input.api_key
                or sentence_input.model
            )
            if sentence_should_clear or sentence_fields_empty:
                sentence_key = ""
            else:
                sentence_key = (
                    sentence_input.api_key
                    or current["sentence_model"]["api_key"]
                )

            new_config = {
                "vision_model": {
                    "base_url": vision_input.base_url,
                    "api_key": vision_key,
                    "model": vision_input.model,
                },
                "sentence_model": {
                    "base_url": sentence_input.base_url,
                    "api_key": sentence_key,
                    "model": sentence_input.model,
                },
                "timeout_seconds": payload.timeout_seconds,
            }
            config.save_config(new_config, resolved_config_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_short_error(exc)) from exc
        return _public_settings(resolved_db_path, resolved_config_path)

    @app.post("/api/settings/test-model")
    async def test_model_endpoint(
        payload: ConnectionTestInput,
    ) -> dict[str, Any]:
        try:
            saved_config = config.load_config(resolved_config_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_short_error(exc)) from exc

        form_values = _connection_form_values(payload)
        if payload.role == "vision":
            saved = saved_config["vision_model"]
        else:
            saved = config.get_sentence_model_config(resolved_config_path)

        candidate = {
            "base_url": form_values["base_url"] or saved["base_url"],
            "api_key": form_values["api_key"] or saved["api_key"],
            "model": form_values["model"] or saved["model"],
        }
        return await run_in_threadpool(
            llm_client.test_model_connection,
            candidate,
            payload.timeout_seconds,
        )

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    return app


app = create_app()

__all__ = ["app", "create_app"]
