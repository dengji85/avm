#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""(片匣 AVM) 统一入口。

既可以启动 Web 服务，也可以使用命令行子命令做脚本化操作：

    python run.py                         # 启动 Web 服务并打开浏览器
    python run.py --port 9000 --no-browser
    python run.py scan                    # 增量扫描媒体库
    python run.py scan --full             # 全量重扫
    python run.py dedupe                  # 列出重复组
    python run.py stats                   # 库规模与磁盘占用
    python run.py export --out lib.csv    # 导出 CSV
    python run.py organize --root D:/AV --dry-run
    python run.py mcp                     # 以 MCP 服务器运行，供外部 AI 客户端连接
"""
import sys
import traceback

SUBCOMMANDS = {"scan", "dedupe", "stats", "export", "organize", "serve", "mcp", "ai-check", "web-check"}


def main() -> int:
    # 打包版无控制台（--windowed）：先把日志接进 data/logs/、让子进程不弹黑框。
    # 必须放在导入 app.cli / uvicorn 之前，后面所有 print 与 uvicorn 日志才能留档。
    from app import desktop_mode, logs
    logs.setup()
    desktop_mode.suppress_child_consoles()
    try:
        from app.cli import main as cli_main
        argv = sys.argv[1:]
        if not argv or argv[0] not in SUBCOMMANDS:
            argv = ["serve"] + argv
        return cli_main(argv)
    except KeyboardInterrupt:
        return 130
    except SystemExit as exc:
        code = exc.code
        if code not in (None, 0):
            desktop_mode.report_fatal(
                "片匣启动失败（退出码 %s）。\n可能是端口被占用，或数据目录不可写。" % code)
            return code if isinstance(code, int) else 1
        return 0
    except BaseException:
        tb = traceback.format_exc()
        try:
            print(tb)
        except Exception:
            pass
        desktop_mode.report_fatal("片匣异常退出：\n" + tb[-800:])
        return 1


if __name__ == "__main__":
    sys.exit(main())
