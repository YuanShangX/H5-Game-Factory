"""Rebuild the exact tested commit and verify each independent archive over offline HTTP."""

import asyncio
import re
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

from app.db.models import Build
from app.errors import AppError
from app.harness import archive
from app.harness.actions import ZERO, reserve, settle
from app.harness.browser import startup
from app.harness.compiler import compile_game
from app.harness.context import Context, StepResult, authorized
from app.harness.files import atomic_write, checked, fingerprint, manifest, sha
from app.harness.project import Project
from app.harness.trials import Trial
from app.production.assets import references
from app.production.brief import encode
from app.production.builds import preview_path, register
from app.production.evidence import verify_report
from app.production.releases import archive_path, materials, passed, verify_materials
from app.production.reports import report_folder, seal, validated_contract
from app.production.testing import replay

FORBIDDEN = re.compile(
    r'(?i)\b(?:LLM_API_KEY|H5_DB_PASSWORD|H5_IMAGE_API_KEY|H5_DATABASE_URL|__TEST__|__DEBUG__|__HARNESS__|__PLAYWRIGHT__|__GAME_TEST__|sourceMappingURL)\b|\b(?:postgresql|postgres)://|[\'"]/api/(?:tasks|batches|ideas|assets|releases|overview)\b|\bsk-[A-Za-z0-9_-]{24,}'
)


def validate_output(ctx: Context, files: dict[str, str]):
    settings = ctx.settings
    private = [
        value.get_secret_value()
        for value in (
            settings.llm_api_key,
            settings.image_api_key,
            settings.db_password,
            settings.database_url_override,
        )
    ]
    for name, content in files.items():
        if name != archive.LICENSE and (
            FORBIDDEN.search(content) or any(v in content for v in private if len(v) >= 8)
        ):
            raise AppError(409, "private_output", "检测到不应交付的内部标记或私密配置，需检查工程")


def source(ctx: Context):
    build = ctx.candidate
    if not build or ctx.claim.phase != "polish" or ctx.claim.stage not in {"package", "verify"}:
        raise AppError(409, "package_source", "请先完成精修和试玩")
    spec = validated_contract(ctx, build)
    is_zip = ctx.claim.stage == "verify"
    if build.kind != ("zip" if is_zip else "preview"):
        raise AppError(409, "package_kind", "当前候选类型与步骤不符")
    try:
        report_id = UUID(ctx.resume["test_report_id"])
    except (KeyError, ValueError, TypeError):
        raise AppError(409, "package_report", "待打包预览缺少精修报告编号") from None
    refs = references(ctx)
    with ctx.sessions() as db:
        preview = db.get(Build, build.source_preview_id) if is_zip else build
        if (
            not preview
            or preview.kind != "preview"
            or preview.git_commit != build.git_commit
            or preview.plan_id != build.plan_id
            or (is_zip and build.source_test_run_id != report_id)
        ):
            raise AppError(409, "package_mismatch", "精修来源、方案或源码不匹配")
        report, rows = passed(db, preview, report_id, "polish")
        assets = materials(db, preview)
        packed = materials(db, build) if is_zip else assets
    expected = {r.path: r.id for r in refs}
    if any({k: a.id for k, a in collection.items()} != expected for collection in (assets, packed)):
        raise AppError(409, "asset_mismatch", "素材引用与已通过的方案不一致")
    verify_report(ctx.settings.data_root, ctx.game_id, report, rows)
    folder = preview_path(ctx.settings.data_root, preview)
    files = manifest(folder)
    archive.validate_names(files)
    verify_materials(ctx.settings.data_root, assets, files)
    if fingerprint(files) != preview.digest or not set(assets) <= set(
        report.environment.get("loaded", [])
    ):
        raise AppError(409, "untested_files", "精修报告缺少实际资源加载证据，或文件已经变化")
    return preview, report_id, refs, spec, folder, files


async def package(ctx: Context) -> StepResult:
    preview, report_id, refs, spec, folder, files = await asyncio.to_thread(source, ctx)
    key = uuid4()
    ticket = await asyncio.to_thread(
        reserve,
        ctx,
        f"zip:{ctx.claim.run_id}",
        "local.zip",
        fingerprint(
            {"preview": str(preview.id), "digest": preview.digest, "report": str(report_id)}
        ),
    )
    try:
        root = ctx.settings.data_root
        project = await asyncio.to_thread(
            Project.create,
            root,
            ctx.game_id,
            ctx.claim.task_id,
            ctx.claim.run_id,
            preview.git_commit,
            ctx.settings.source_limit,
        )
        compiled = await compile_game(project, spec.engine, spec.title)
        if not compiled["ok"]:
            raise AppError(409, "rebuild_failed", "精修提交不能重建，请检查编译器与工程")
        validate_output(ctx, compiled["files"])
        rebuilt = {k: sha(v.encode()) for k, v in compiled["files"].items()}
        rebuilt.update({r.path: r.digest for r in refs})
        if rebuilt != files:
            raise AppError(409, "rebuild_mismatch", "重建结果与精修试玩版不符，需要重新开发和验证")
        await asyncio.to_thread(ctx.check)
        raw = await asyncio.to_thread(archive.pack, folder, files)
        digest = sha(raw)
        path = checked(root, f"games/{ctx.game_id}/builds/{key}/game.zip")
        await asyncio.to_thread(atomic_write, path, raw)
        await asyncio.to_thread(archive.read_archive, path, digest)
        version = await asyncio.to_thread(
            register,
            ctx,
            key,
            path,
            digest,
            preview.git_commit,
            refs,
            boot_ok=False,
            report_id=report_id,
        )
    except BaseException:
        await asyncio.shield(asyncio.to_thread(settle, ctx, ticket, "failed", cost=ZERO))
        raise
    result = {
        "build_id": str(key),
        "source_preview_id": str(preview.id),
        "source_test_run_id": str(report_id),
        "digest": digest,
        "version": version,
        "bytes": len(raw),
        "commit": preview.git_commit,
    }
    await asyncio.to_thread(settle, ctx, ticket, "succeeded", cost=ZERO, result=result)
    return StepResult(
        outcome="ready",
        summary=f"已打包 v{version} · {len(files)} 个文件，等待独立解压验收",
        data=result,
    )


def booted(ctx: Context):
    with ctx.sessions.begin() as db:
        task = authorized(db, ctx.claim)
        candidate = db.get(Build, ctx.candidate.id, with_for_update=True)
        if (
            task.candidate_build_id != candidate.id
            or candidate.digest != ctx.candidate.digest
            or candidate.kind != "zip"
        ):
            raise AppError(409, "zip_changed", "待验收的正式包已切换")
        candidate.boot_ok = True


def corrupt(ctx: Context, reason: str) -> StepResult:
    # No report may claim the registered digest if the ZIP bytes could not be read/verified.
    path = checked(ctx.settings.data_root, f"games/{ctx.game_id}/logs/{ctx.claim.run_id}.json")
    atomic_write(
        path,
        encode(
            {"build_id": str(ctx.candidate.id), "expected": ctx.candidate.digest, "problem": reason}
        ).encode(),
    )
    return StepResult(
        outcome="repair_package",
        summary=reason,
        issues=[reason],
        data={"failure_key": fingerprint(reason)},
        evidence=[path.relative_to(ctx.settings.data_root).as_posix()],
    )


async def verify(ctx: Context) -> StepResult:
    preview, source_id, _, spec, _, files = await asyncio.to_thread(source, ctx)
    build = ctx.candidate
    root = ctx.settings.data_root
    path = archive_path(root, build)
    report_id = uuid4()
    trial = Trial(report_folder(ctx, report_id))
    try:
        raw = await asyncio.to_thread(archive.read_archive, path, build.digest)
    except archive.ArchiveError as exc:
        return await asyncio.to_thread(corrupt, ctx, exc.message)
    receipt = {
        "sha256": sha(raw),
        "source_preview_id": str(preview.id),
        "source_test_run_id": str(source_id),
        "bytes": len(raw),
        "fresh": True,
    }
    with tempfile.TemporaryDirectory(prefix="verify-", dir=path.parent) as temp:
        site = Path(temp) / "site"
        try:
            missing = await asyncio.to_thread(archive.unpack, raw, site, files)
            extracted = await asyncio.to_thread(manifest, site)
            receipt.update(files=extracted, missing=missing)
            if missing:
                trial.fail("load", "ZIP 缺少文件：" + "、".join(missing), "package")
            if extracted.keys() >= archive.CORE:
                boot = await startup(site, fingerprint(extracted), spec.devices[0])
                receipt["startup"] = boot
                if not boot["ok"]:
                    trial.fail(
                        "load",
                        "解压后启动异常：" + "、".join(boot["errors"]),
                        "package" if missing else "code",
                    )
                if not trial.blockers:
                    await asyncio.to_thread(booted, ctx)
                    trial = await replay(ctx, site, preview.digest, spec, report_id)
        except archive.ArchiveError as exc:
            trial.fail("load", exc.message, "package")
        trial.environment["archive"] = receipt
        try:
            await asyncio.to_thread(archive.read_archive, path, build.digest)
        except archive.ArchiveError as exc:
            return await asyncio.to_thread(corrupt, ctx, exc.message)
        if not trial.blockers:
            await asyncio.to_thread(source, ctx)
        return await asyncio.to_thread(seal, ctx, report_id, trial, receipt["sha256"])
