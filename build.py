# -*- coding: utf-8 -*-
"""
把「片匣」打包成 Windows 单文件可执行程序（--onefile）。

用法：
    python build.py

产物： dist/AVM-<版本号>.exe（如 AVM-1.12.0.exe）
- 双击即启动本地服务，**不弹命令行窗口**（--windowed），系统托盘显示图标，
  右键可打开界面 / 打开数据目录 / 退出；启动后自动打开浏览器访问 Web UI。
- 日志分类写入 exe 同级 data/logs/{app,task,error,access}（自动清理，设置页可查看/导出诊断包），启动失败会弹系统提示框。
- 数据（library.db / covers / avatars / config.json）保存在 exe 同级的 data/ 目录，
  方便整体拷贝备份。
- 前端静态资源已打包进程序，无需额外文件。

停止：托盘图标右键 → 退出，或在网页 设置 → 后台与启动 → 退出服务。
"""
import re
import os
import sys
import datetime
import shutil
import PyInstaller.__main__

# UPX 能把 onefile 产物再压一截，但它不是 Python 依赖，需要系统单独安装。
# 显式探测：装了就传给 PyInstaller，没装就 --noupx，避免不同机器上
# 「有时压缩有时不压缩」导致产物体积不可预期。
_upx = shutil.which("upx")
if _upx:
    _upx_args = ["--upx-dir", os.path.dirname(_upx)]
    print("[build] UPX detected, compression enabled: %s" % _upx)
else:
    _upx_args = ["--noupx"]
    print("[build] UPX not found, compression skipped")

# Windows CI 的控制台默认可能是 cp1252 等非 UTF-8 编码，脚本里的中文 print 会抛
# UnicodeEncodeError。这里把标准输出统一切到 UTF-8（环境不支持时静默跳过）。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

API_PY = os.path.join("app", "api.py")
BUILD_DATE_RE = re.compile(r'(BUILD_DATE\s*=\s*)"[^"]*"')
PLACEHOLDER = '"2026-08-16"'

VERSION_RE = re.compile(r'__version__\s*=\s*"([^"]+)"')
with open(os.path.join("app", "__init__.py"), "r", encoding="utf-8") as _f:
    _ver = VERSION_RE.search(_f.read())
APP_VERSION = _ver.group(1) if _ver else "dev"
DIST_NAME = "AVM-%s" % APP_VERSION


def _rewrite_build_date():
    """打包时把 BUILD_DATE 常量重写成本地构建当天日期，并返回原内容以便还原。"""
    today = datetime.date.today().strftime("%Y-%m-%d")
    with open(API_PY, "r", encoding="utf-8") as f:
        src = f.read()
    if not BUILD_DATE_RE.search(src):
        return None
    new_src = BUILD_DATE_RE.sub(r'\g<1>"%s"' % today, src, count=1)
    with open(API_PY, "w", encoding="utf-8") as f:
        f.write(new_src)
    # 输出保持纯 ASCII：CI（尤其 Windows runner）控制台编码可能是 cp1252，
    # 打印中文会抛 UnicodeEncodeError 直接中断构建。
    print("[build] BUILD_DATE written: %s" % today)
    return src


def _restore_build_date(original_src):
    """还原 api.py，避免打包脚本污染工作区 / git。"""
    if original_src is None:
        return
    with open(API_PY, "w", encoding="utf-8") as f:
        f.write(original_src)
    print("[build] restored %s" % API_PY)


_original_api = _rewrite_build_date()
try:
    PyInstaller.__main__.run([
    "run.py",
    "--name", DIST_NAME,
    "--onefile",
    # 无控制台窗口（桌面版形态：托盘图标 + 浏览器）。日志分类落 data/logs/，
    # 子进程不闪黑框、启动失败弹窗见 app/desktop_mode.py 与 app/logs.py。
    "--windowed",
    "--icon", os.path.join("web_src", "public", "favicon.ico"),
    "--paths", ".",
    "--add-data", "web_dist;web_dist",
    # 竖版海报智能裁切的 YuNet 人脸模型（227KB）：封面裁切是核心体验，随包内置，
    # 不依赖首次联网下载。faces.model_path 会按「组件目录 > 内置 > data/models」查找。
    "--add-data", os.path.join("app", "assets", "face_detection_yunet_2023mar.onnx") + ";assets",
    # opencv 运行库有 50MB+，不值得让所有人为「还没用上的功能」买单：
    # 不打进安装包，需要智能裁切的用户去 扩展组件 → 人脸定位 一键安装（打包版
    # 下载预打包 zip、源码版 pip --target）。没装时 faces.py 自动退回右侧裁。
    "--exclude-module", "cv2",
    # numpy 只为 cv2 服务（faces.face_center 推理用），全项目再无使用者：
    # 随 opencv 组件一起装进组件目录，不占安装包体积。
    "--exclude-module", "numpy",
    "--collect-submodules", "app",
    "--hidden-import", "uvicorn.logging",
    "--hidden-import", "uvicorn.lifespan.on",
    "--hidden-import", "uvicorn.protocols.http.auto",
    "--hidden-import", "uvicorn.protocols.websockets.auto",
    "--hidden-import", "uvicorn.loops.auto",
    "--hidden-import", "uvicorn.workers",
    "--hidden-import", "multipart",
    "--hidden-import", "email.mime.text",
    "--hidden-import", "email.mime.multipart",
    "--hidden-import", "charset_normalizer",
    # PIL._avif 是 AVIF 编解码插件（压缩后 4.1MB，占包体 17%）：项目从不处理
    # AVIF —— Accept 头不请求它，_looks_like_image 的魔数校验也只认
    # JPEG/PNG/GIF/WEBP。纯死重，不打进包。
    "--exclude-module", "PIL._avif",
    # watchfiles 是 uvicorn --reload（开发热重载）的可选依赖，打包版用不到
    "--exclude-module", "watchfiles",
    # playwright 是「在线来源续期」的可选无头浏览器兜底（app/online_refresh.py
    # 里 try/except 导入）。本机装过它时 PyInstaller 会顺着 import 把整个驱动
    # （node.exe 95MB+）打进来，包体从 20MB 涨到 62MB；打包版不内置它，
    # 运行时导入失败会自动降级为静态抓取。
    "--exclude-module", "playwright",
    # brotli 同理：httpx 的可选解码器，本机装过就会被顺带带入（约 0.8MB）
    "--exclude-module", "brotli",
    # 语音对白提取是可选组件（依赖约 170MB + 模型 460MB），
    # 绝不打进主程序：用户需要时另装，用 AVM_ASR_LIBS 指向即可。
    "--exclude-module", "faster_whisper",
    "--exclude-module", "ctranslate2",
    "--exclude-module", "onnxruntime",
    "--exclude-module", "tokenizers",
    "--exclude-module", "huggingface_hub",
    "--exclude-module", "hf_xet",
    "--exclude-module", "av",
    "--clean",
    "--noconfirm",
    *_upx_args,
])
finally:
    _restore_build_date(_original_api)


def _export_userscript():
    """把浏览器用户脚本按版本号复制进 dist/，让它跟着 Release 一起发。

    文件名带插件自己的版本（avm-companion-0.5.8.user.js，**与主程序版本无关**）：
    用户脚本管理器的安装页只显示文件名，带版本才能一眼看出装的是哪一版；
    不带版本的话浏览器会把两份当同一个脚本，用户也没法对照更新说明。

    脚本缺失时只打印跳过，不让打包失败——插件不是运行必要条件。
    """
    src = os.path.join("extension", "avm-companion.user.js")
    if not os.path.exists(src):
        print("[build] userscript missing, skipped")
        return None
    with open(src, "r", encoding="utf-8") as f:
        head = f.read(800)            # 版本号在 UserScript 头里，前 800 字足够
    m = re.search(r'@version\s+([0-9][0-9.]*)', head)
    ver = m.group(1) if m else "dev"
    os.makedirs("dist", exist_ok=True)
    out = os.path.join("dist", "avm-companion-%s.user.js" % ver)
    shutil.copyfile(src, out)
    print("[build] userscript exported: %s" % out)
    return out


_export_userscript()
