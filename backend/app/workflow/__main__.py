"""Initialize the checkpointer or run the independent production worker."""

import argparse
import asyncio

from app.config import get_settings
from app.errors import AppError
from app.logging_setup import configure_logging
from app.workflow.control import request_drain, wait_stopped


def main():
    parser = argparse.ArgumentParser(description="H5 Game Factory 后台任务")
    parser.add_argument("command", choices=["setup", "once", "serve", "drain", "reconcile"])
    parser.add_argument("--timeout", type=int, help="平稳停机最多等待多少秒，超时后请求仍然有效")
    parser.add_argument(
        "--workers", type=int, choices=range(1, 13), help="固定当前服务的并发数，覆盖本机设置"
    )
    args = parser.parse_args()
    if args.workers and args.command != "serve":
        parser.error("--workers 仅供 serve 使用")
    if args.timeout is not None and (args.command != "drain" or args.timeout < 1):
        parser.error("--timeout 仅供 drain 使用，需要正整数秒")
    settings = get_settings()
    configure_logging(settings.log_level)
    if args.command == "drain":
        try:
            pools = request_drain(settings)
            if not pools:
                print("当前数据目录没有在线 Worker。")
                return
            print(
                f"已请求 {len(pools)} 个 Worker 进程停止领取新步骤，等待在途步骤和回执。",
                flush=True,
            )
            wait_stopped(pools, args.timeout or 300)
            print("后台已平稳停止，未领取的步骤会等到 Worker 重新启动。")
        except AppError as error:
            parser.exit(1, error.message + "\n")
        except OSError:
            parser.exit(1, "无法确认停机结果，请检查数据目录的读写权限及 Worker 心跳。\n")
        except KeyboardInterrupt:
            parser.exit(130, "已退出等待。已送达的停机请求仍然有效。\n")
        return
    run_worker(args, settings)


def run_worker(args, settings):
    # Stopping a local pool needs neither the model/browser stack nor a database session.
    from app.db.connection import build_engine, session_factory
    from app.harness.context import Harness
    from app.health import inspect_readiness
    from app.production import handlers
    from app.workflow.checkpoints import checkpoints
    from app.workflow.graph import Workflow
    from app.workflow.pool import WorkerPool
    from app.workflow.reconciliation import recover_receipts
    from app.workflow.worker import Worker

    engine = build_engine(settings.sqlalchemy_url)
    try:
        inspect_readiness(engine)
        with checkpoints(engine) as saver:
            if args.command == "setup":
                print("LangGraph PostgreSQL checkpointer ready", len(saver.MIGRATIONS))
                return
            sessions = session_factory(engine)
            if args.command == "serve":
                pool = WorkerPool(sessions, settings, saver, handlers(), workers=args.workers)
                asyncio.run(pool.serve(asyncio.Event()))
                return
            asyncio.run(recover_receipts(sessions, settings))
            if args.command == "reconcile":
                print("已检查待核对回执，未确认的费用继续预留")
                return
            worker = Worker(Workflow(Harness(sessions, settings, handlers()), saver))
            print("已执行一个步骤" if asyncio.run(worker.once()) else "暂无可领取步骤")
    except KeyboardInterrupt:
        pass
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
