# -*- coding: utf-8 -*-
"""配置读写。

所有运行期数据（数据库、封面、配置）都放在项目根目录的 data/ 下，
便于整体备份或迁移。
"""
from __future__ import annotations

import copy
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List

if getattr(sys, "frozen", False):
    # PyInstaller 打包后运行：数据目录放在 exe 同级（便于备份/迁移），
    # 前端静态资源在解包目录（_MEIPASS）里。
    BASE_DIR = Path(sys.executable).resolve().parent
    _MEIPASS = Path(getattr(sys, "_MEIPASS", str(BASE_DIR)))
    WEB_DIR = _MEIPASS / "web_dist"
else:
    BASE_DIR = Path(__file__).resolve().parent.parent
    WEB_DIR = BASE_DIR / "web_dist"
# 数据目录：默认项目根 / exe 同级的 data/；容器 / NAS 部署用 AVM_DATA_DIR 指向挂载卷。
_env_data_dir = os.environ.get("AVM_DATA_DIR", "").strip()
DATA_DIR = Path(_env_data_dir).expanduser() if _env_data_dir else BASE_DIR / "data"
COVER_DIR = DATA_DIR / "covers"
AVATAR_DIR = DATA_DIR / "avatars"
FANART_DIR = DATA_DIR / "fanarts"
# 浏览器播放兼容层的重封装产物（-c:v copy 快速转封装为 MP4），可安全删除
REMUX_DIR = DATA_DIR / "remux"
DB_PATH = DATA_DIR / "library.db"
CONFIG_PATH = DATA_DIR / "config.json"
# 完整访问令牌的落盘文件（权限 0600）：启动日志只打印掩码，容器 / NAS 用户从这里取
TOKEN_FILE = DATA_DIR / "access_token.txt"
# 是否运行在容器内。容器经端口映射 / 同机反代时无法区分「真本机」，
# 因此「本机免令牌」在容器里默认关闭（详见 docs/安全与隐私设计.md）。
IN_CONTAINER = os.environ.get("AVM_CONTAINER", "").strip() == "1"


def _resolve_dir(cfg_value: str | None, default: Path) -> Path:
    """解析目录配置：相对路径基于 DATA_DIR，绝对路径直接使用（便于迁移/独立磁盘）。"""
    if not cfg_value:
        return default
    p = Path(str(cfg_value))
    if not p.is_absolute():
        p = DATA_DIR / p
    return p


def avatar_dir(cfg: Dict[str, Any] | None = None) -> Path:
    cfg = cfg or load_config()
    return _resolve_dir(cfg.get("media", {}).get("avatar_dir"), AVATAR_DIR)


def fanart_dir(cfg: Dict[str, Any] | None = None) -> Path:
    cfg = cfg or load_config()
    return _resolve_dir(cfg.get("media", {}).get("fanart_dir"), FANART_DIR)


_LOCK = threading.RLock()
_CACHE: Dict[str, Any] | None = None

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# 预置的常用在线站点。详情页「打开在线页面」直接用它，
# 用户不必先去设置页添加并保存一次才有得点；可在设置页自由增删改。
# lower=true 表示跳转前把 {code} 转为小写（JavBus / 123av 等路径用小写番号）。
# 与前端 SettingsView 的 PRESET_SITES 保持一致。
DEFAULT_ONLINE_SITES: List[Dict[str, Any]] = [
    # kind：meta=元数据查询站（有资料页不等于能看），watch=在线观看站
    # 订阅「在线资源」探测只认 watch 站；meta 站命中只作弱提示
    {"id": "preset_javbus", "name": "JavBus", "url": "https://javbus.com/{code}",
     "lower": True, "kind": "meta", "enabled": True},
    {"id": "preset_javwiki", "name": "AV-Wiki", "url": "https://av-wiki.net/{code}/",
     "lower": False, "kind": "meta", "enabled": True},
    {"id": "preset_javdb", "name": "JavDB", "url": "https://javdb.com/search?q={code}",
     "lower": True, "kind": "meta", "enabled": True},
    {"id": "preset_javlibrary", "name": "JavLibrary",
     "url": "https://www.javlibrary.com/cn/vl_searchbyid.php?keyword={code}",
     "lower": False, "kind": "meta", "enabled": True},
    {"id": "preset_missav", "name": "123av", "url": "https://123av.com/cn/v/{code}",
     "lower": True, "kind": "watch", "enabled": True},
    {"id": "preset_jable", "name": "Jable", "url": "https://jable.tv/videos/{code}/",
     "lower": True, "kind": "watch", "enabled": True},
]

DEFAULT_CONFIG: Dict[str, Any] = {
    # 预览图密度：smart=按时长自适应 / low=稀疏省空间 / high=精细（影响抽帧张数）
    "previews_quality": "smart",
    # 精彩时刻预览短片：打点后为标记生成 4 秒静音循环 mp4（仅本地文件）。
    # 关掉后只保留静态缩略图；磁盘占用上限按最久未访问清理（0 = 不限制）。
    "markers": {
        "preview": True,
        "preview_limit_mb": 200,
    },
    # 广告片检测（内容级，见 app/adcheck.py）：抽帧统计「片头/片尾/整片的文字条比例」，
    # 用于找出片头拼宣传片、全程带跑马灯的劣质片源。阈值越高越保守。
    "adcheck": {
        "enabled": True,
        "head_seconds": 240.0,      # 片头扫描时长（秒）
        "head_interval": 2.0,       # 片头抽帧间隔（秒）：越小定位越准，加密几乎不增加耗时
        "tail_seconds": 110.0,      # 片尾扫描时长（秒）
        "tail_interval": 4.0,       # 片尾抽帧间隔（秒）
        "body_frames": 8,           # 片中基准帧数（用于算「片头 vs 片中」比值）
        "workers": 4,               # 片中基准段的 seek 并发
        "threshold_likely": 65,     # ≥ 该分：高度疑似广告片
        "threshold_suspect": 35,    # ≥ 该分：可疑
        "keep_sheet": True,         # 保留证据拼版（data/adcheck/<movie_id>.jpg）
        "max_sheet_width": 2400,    # 证据拼版最大宽度（像素）
    },
    # 常用在线站点：详情页一键打开该影片在各站的页面
    "online_sites": copy.deepcopy(DEFAULT_ONLINE_SITES),
    "library": {
        # 需要扫描的根目录，例如 "D:/Media/Movies"
        "paths": [],
        "video_extensions": [
            ".mp4", ".mkv", ".avi", ".wmv", ".mov", ".ts", ".m2ts", ".m4v",
            ".flv", ".rmvb", ".rm", ".mpg", ".mpeg", ".webm", ".vob", ".iso", ".strm",
        ],
        # 小于该体积的文件视为预览片/样片，直接跳过
        "min_size_mb": 100,
        # 扫描时探测内嵌字幕（判断是否真的自带中文字幕，与元数据标注区分）。
        # 每部片多花 0.2–2 秒；已有库升级后第一次扫描会补测，之后按 size/mtime 增量跳过。
        "probe_subtitles": True,
        # 扫描完成后自动清理失效记录（磁盘已删的文件 / 空影片 / 孤儿元数据）
        "auto_cleanup": True,
        # 「文件在磁盘上消失」后的宽限天数：先标记缺失并保留记录，超过这个天数才在
        # 清理时真正删除。避免外置盘/网络盘临时掉线、下载器临时移走文件导致误删数据。
        # 0 = 不保留（扫描发现即清理，即旧行为）。
        "missing_grace_days": 30,
        # 删除影片文件时是否移入回收站（可恢复）。false = 永久删除，不可恢复。
        # true：去重 / 劣质片清理进应用内回收站（同盘 .avm_trash，可在「最近删除」还原）；
        # 影片整部删除（trash_file）仍走系统回收站。
        "delete_to_recycle_bin": True,
        # 应用内回收站保留天数：超期文件在启动 / 打开「最近删除」时清理
        "trash_keep_days": 30,
        # 扫描时忽略的临时/未完成文件后缀（下载器边下边写，避免把半成品入库）
        "ignore_suffixes": [".part", ".tmp", ".!qb", ".aria2", ".crdownload", ".downloading", ".partial"],
        # 自动扫描间隔（分钟）。0=关闭，后台会按间隔增量扫描媒体库。
        "auto_scan_interval": 0,
        # 目录监控：盯住下载目录，一有新文件就自动触发增量扫描（下载完自动入库）。
        # watch_dirs 可与扫描目录相同，也可以只放下载目录；interval 为轮询秒数。
        "watch_enabled": False,
        "watch_dirs": [],
        "watch_interval_sec": 15,
        # 监控触发扫描后，是否顺带对未刮削的影片自动刮削
        "watch_auto_scrape": False,
        # 文件名包含这些关键词时跳过（大小写不敏感；扫描与目录监控共用）
        "ignore_keywords": ["sample", "trailer", "预告", "花絮", "特典"],
        # 扫描 / 监控时跳过的目录名（大小写不敏感，如 NAS 缩略图目录、回收站）
        "ignore_dirs": [
            "@eaDir", "#recycle", "$RECYCLE.BIN", "System Volume Information",
            ".git", ".svn", "extrafanart", "extrathumbs", "BDMV", "CERTIFICATE",
        ],
    },
    # 在线字幕匹配：只按番号出站查询，绝不上传文件名 / 路径 / 视频内容。
    # 多个源并行检索、限时返回结果，再跨源择优；任何单源失败都不影响其它源。
    "subtitles": {
        "enabled": True,
        # 内置源：subtitlecat（按番号聚合，主力）/ thunder（迅雷中文补充）
        # opensubtitles（全球多语言，需免费 API Key）/ assrt（伪射手中文，需免费 Token）
        # custom（自定义 JSON 字幕 API，可配多个实例）
        "providers": ["subtitlecat", "thunder", "opensubtitles", "assrt", "custom"],
        # 升级前只启用过旧的两源时，由 _migrate_legacy 一次性补齐新源
        "sources_migrated_v2": False,
        # 单次 HTTP 超时（秒）与每个源的请求间隔（毫秒），避免把字幕站打挂
        "timeout": 15,
        "delay_ms": 800,
        # 单部影片最多展示多少条候选
        "max_candidates": 24,
        # 一次搜索的总时限（秒）：源再多也只等这么久，慢源到点直接放弃
        "search_timeout": 12,
        "max_workers": 10,
        # 番号写法：主写法（原样）查不够才并行试备用写法
        "max_variants": 4,
        "variant_rounds": 2,
        "enough_candidates": 6,
        # 搜索结果短缓存（秒），重复点「搜索」不再重复出站；0=关闭
        "cache_ttl": 300,
        # 单源抓取上限，防止模糊搜索把菜单塞满
        "max_per_source": 20,
        "per_page": 6,
        "max_pages": 4,
        # 语言偏好只影响排序，不用来过滤：其它语种可交给 AI 翻译
        "lang_priority": ["简体中文", "日中双语", "繁体中文", "中文", "日文", "英文"],
        # 凭据：GET /config 不下发，PUT /config 传空串表示不修改
        "opensubtitles_key": "",
        "assrt_token": "",
        # 自定义字幕源实例：[{name,url,root,fields,hosts,headers,require_code,enabled}]
        "custom_sources": [],
        "user_agent": DEFAULT_UA,
    },
    "cover": {
        # 扫描时自动嗅探同目录下的本地封面图
        "auto_local": True,
        # 刮削任务结束后，自动为仍无封面的影片从视频抽帧兜底（临时占位，刮削到正式海报会覆盖）
        "auto_extract": True,
        # 允许从元数据源返回的 URL 下载封面
        "download": True,
        "timeout": 20,
        # 没有封面时用番号生成占位图
        "placeholder": True,
    },
    # 网络代理（统一出口）：刮削、封面下载、字幕源、在线播放 / 来源验证、
    # 更新检查等所有外部请求共用；留空 = 直连（仍跟随系统环境变量）。
    # 本机 / 内网地址（Emby、DLNA、127.0.0.1 的 MetaTube）自动直连，不会被代理绕坏。
    "network": {
        "proxy": "",
    },
    "stream": {
        # 浏览器播放失败时，自动用 ffmpeg 重封装为 MP4 再试：
        # 视频流直接复制（-c:v copy，零重编码、几乎不耗 CPU），仅音轨转 AAC。
        # 仅当视频编码本身可被浏览器解码（H.264）时才重封装；HEVC 等直接走系统播放器。
        "auto_remux": True,
        # 重封装缓存目录（data/remux）大小上限 MB；超出后按最久未访问清理，0=不限制
        "remux_cache_mb": 4096,
        # 网络串流（.strm）：默认让浏览器直连目标地址（省服务器带宽）；
        # 源站有防盗链 / 不允许跨域时打开代理，视频字节全部经本服务中转。
        "strm_proxy": False,
        # HLS 交给浏览器直连（hls.js 直接请求原始 m3u8，不经过服务端代理）。
        # 适用场景：源站对服务端请求做 Cloudflare 人机校验，而浏览器指纹能过；
        # 跨域被拒时播放器会自动回退到服务端代理，再失败则提示回源站。
        "hls_direct": False,
        # 在线来源自动续期：播放前有限等待同步换新地址 + 后台定时巡检过期来源。
        # 服务端 HTTP 抓不到时（Cloudflare 人机校验 / 播放器脚本拉流）可交给
        # 本机无头浏览器打开来源页面截获 m3u8；仍失败则留可读原因并提示回写。
        "auto_renew": True,
        "auto_renew_interval": 10,      # 分钟；<=0 关闭后台巡检
        "renew_cooldown": 30,           # 分钟；同一来源在冷却期内不重复回源站
        # 无头浏览器兜底：一次性会话，不注入站点 Cookie、不登录
        "browser_refresh": True,
        "browser_timeout": 30,          # 秒；等待人机校验通过 + 播放器发起请求

        # 在线来源选源偏好：中文字幕优先 > 清晰度 > priority / 主源。
        # 字幕只认「有依据的 zh」（站点标题标注或 HLS 字幕轨），未知不当成有字幕；
        # 清晰度取播放列表声明或 ffprobe 探测值，未知按 0 处理（排在已知之后）。
        "prefer_subtitle": True,
        "prefer_quality": True,
        # 入库 / 续期成功后自动探测一次清晰度与字幕轨（只探从没探过的来源）。
        # 失败只写说明，不影响播放；探测不额外拉分片，只在后台跑。
        "probe_media": True,
        "probe_timeout": 30,            # 秒；单条来源 ffprobe 超时

        # 分片缓存加速：把播过的 HLS 分片留在内存（LRU + 5 分钟），回看 / 拖动 /
        # 抖动重取同一段不再回源；取到某段后还会后台预取后面几段，减少播放中的停顿。
        # 只缓存整段 GET 的分片与外挂字幕，Range 请求、播放列表、直链 MP4 一律透传。
        "cache_segments": True,
        "cache_mb": 64,                 # 内存上限 MB；超限按最久未用淘汰，0 = 关闭
        "cache_ttl": 300,               # 秒；单段保留时长
        # 磁盘缓存：把分片顺手存到 data/stream_cache（内存那点只够正在播的前后，
        # 退出播放器就没了；落盘后下次再看同一部、甚至重启后都能直接命中）。
        # 只存分片，不含播放列表与密钥；键按「域名 + 路径」算，签名变了也能命中。
        "disk_cache": True,
        # 上限 6144 MB（6 GB）：一部两小时片约 0.8–1 GB，够反复切换着看六七部；
        # 小于这个量级时，第二部还没看完就把第一部挤掉了，等于白缓存。
        "disk_cache_mb": 6144,          # 磁盘上限 MB；超限按最久未访问删到 80%，0 = 关闭
        # 预读：按「秒」而不是按「段」定窗口（分片时长 2–10 秒不等，按段算短分片
        # 缓不住、长分片又会拉太多）。源站常按单连接限速，多开几路并发才吃满带宽：
        # 实测同一部片 2 路合计约 0.25 MB/s（几乎等于码率，缓冲长不起来），
        # 4 路约 0.49 MB/s（约 2.5 倍实时，缓冲能稳定爬到 30–60 秒）。
        "prefetch_seconds": 60,
        "prefetch_count": 20,           # 预读窗口的段数上限（防超短分片排上千个任务）
        "prefetch_workers": 4,          # 同时预取几段；预取有独立线程池，不占短任务池
        # 空闲预取：播放器暂停后由前端显式告知「从当前位置往后预下」，让跳转超过
        # 浏览器 60 秒缓冲上限时也能直接读本地磁盘。默认 5 分钟、2 路低并发，
        # 播放中不参与，避免抢当前播放那一路带宽；播放恢复 / 关闭播放器即停。
        "idle_prefetch": True,
        "idle_prefetch_seconds": 300,   # 往后预下多少秒内容（0 = 关闭）
        "idle_prefetch_workers": 2,     # 空闲预取的并发；独立线程池，低并发即可
        "idle_prefetch_mb": 512,        # 单次空闲预下的字节上限 MB（0 = 不限，仍受磁盘上限约束）
        # 智能出站：能直连的主机不走代理（判定按主机记住 6 小时）。
        # 未知主机仍先走代理保证能播，同时后台试一次直连；关掉则一律走代理。
        "smart_egress": True,

        # 服务端代拉播放列表 / 分片时附加的 Referer 与 UA；留空 = 影片页面地址 + 浏览器 UA
        # （出站代理统一在 network.proxy，不再有单独的上游代理）
        "strm_referer": "",
        # full = 完整影片页面地址；origin = 只带站点根地址（部分 CDN 只认这个）
        "strm_referer_mode": "full",
        "strm_user_agent": "",
        # 额外请求头（键值对象）；Cookie / Authorization 等凭据类头会被过滤
        "strm_extra_headers": {},
    },
    # MetaTube 刮削引擎（外部开源服务，Apache-2.0）：补齐自研刮削器没有的源，
    # 主要是 FC2、无码厂、素人站与官方源（fanza / mgstage / sod）。
    # 两种形态：external=连已有实例；managed=本程序下载二进制并托管子进程。
    "metatube": {
        "enabled": False,
        "mode": "external",
        "base_url": "http://127.0.0.1:18080",
        # 服务端访问令牌（服务端非空即鉴权；本地托管时由本程序生成）
        "token": "",
        # managed 模式：程序启动时自动拉起子进程
        "auto_start": True,
        # managed 模式使用的端口（被占用时自动顺延）
        "port": 18080,
        # 单次请求超时（秒）
        "timeout": 15,
    },
    "scraper": {
        "enabled": True,
        # 抓取顺序，先命中的先用；可选 javbus / javdb / avwiki / local_nfo / http_json / http_html
        # local_nfo 置前：本地 nfo/json 是用户自己整理的权威数据，且完全离线、零延迟；
        # 影片没有 nfo 时它直接未命中，自动落到在线源，无额外成本。缺失字段由后续源补齐。
        # avwiki 固定沉底（见 providers.ALWAYS_LAST）：它只收录素人片且抓取开销大，
        # 作为补充源在最后补查女优真名，避免普通番号为它空转拖慢整体速度。
        "order": ["local_nfo", "javbus", "javdb", "avwiki"],
        "timeout": 20,
        # 并发抓取线程数；网络 IO 密集型，适度提高可显著加速（建议 2-8）
        "workers": 4,
        # 每条请求之间的间隔（毫秒），避免把数据源打挂
        "delay_ms": 800,
        # 本机 Chrome 调试端口（在线来源续期 / 探测的无头浏览器兜底用；被占用自动顺延）
        "chrome_debug_port": 9222,
        "user_agent": DEFAULT_UA,
        "overwrite": False,  # 是否覆盖已有的人工编辑结果
        "javbus": {
            "enabled": True,
            "name": "JavBus",
            "base_url": "https://www.javbus.com",
            # 镜像地址：有镜像时先逐个直连尝试（不走代理、更快），全部失败再回退
            # 原站 base_url（按 direct / 全局 network.proxy 出站）。
            "mirrors": [],
            # 本数据源始终直连（不走全局代理）；镜像本身已强制直连，无需勾选
            "direct": False,
            # 从浏览器复制的 Cloudflare clearance Cookie，格式：cf_clearance=xxxx; 其他=yyy
            # 仅在被 Cloudflare 拦截时填写，留空则尝试直连
            "cookie": "",
        },
        "javdb": {
            "enabled": True,
            "name": "JavDB",
            "base_url": "https://javdb.com",
            "mirrors": [],
            "direct": False,
            "cookie": "",
        },
        "avwiki": {
            "enabled": True,
            "name": "AV-Wiki (素人)",
            "base_url": "https://av-wiki.net",
            "mirrors": [],
            "direct": False,
        },
        # FC2-PPV 专用元数据源（MetaTube 内置的 FC2 源失效后的替代）：
        # 只对 FC2 番号发请求，其它番号在 can_handle 阶段就跳过，零开销。
        "fc2db": {
            "enabled": True,
            "name": "FC2DB",
            "base_url": "https://fc2db.net",
            "mirrors": [],
            "direct": False,
        },
        "http_json": {
            "enabled": False,
            "name": "自定义 JSON 接口",
            # {code} 会被替换成番号，例如 http://127.0.0.1:8080/api/movie/{code}
            "url": "",
            "headers": {},
            # JSON 中数据对象的位置，支持点号与数组下标，如 "data.0"，留空表示根节点
            "root": "",
            # 左边是本工具字段，右边是数据源 JSON 里的取值路径
            "fields": {
                "title": "title",
                "original_title": "original_title",
                "release_date": "release_date",
                "runtime": "runtime",
                "studio": "studio",
                "publisher": "publisher",
                "series": "series",
                "director": "director",
                "plot": "plot",
                "rating": "rating",
                "cover": "cover",
                "actresses": "actresses",
                "genres": "genres",
            },
        },
        "http_html": {
            "enabled": False,
            "name": "自定义网页规则",
            # 详情页地址模板，{code} 会被替换成番号
            "detail_url": "",
            # 若需要先搜索再进详情页，填搜索地址模板 + 结果链接选择器
            "search_url": "",
            "result_link_selector": "",
            "headers": {},
            # 每个字段: {"css": "选择器", "attr": "text|src|href|...", "multi": false, "regex": ""}
            "selectors": {
                "title": {"css": "", "attr": "text"},
                "cover": {"css": "", "attr": "src"},
                "release_date": {"css": "", "attr": "text", "regex": "(\\d{4}-\\d{2}-\\d{2})"},
                "runtime": {"css": "", "attr": "text", "regex": "(\\d+)"},
                "studio": {"css": "", "attr": "text"},
                "publisher": {"css": "", "attr": "text"},
                "series": {"css": "", "attr": "text"},
                "director": {"css": "", "attr": "text"},
                "plot": {"css": "", "attr": "text"},
                "rating": {"css": "", "attr": "text", "regex": "([\\d.]+)"},
                "actresses": {"css": "", "attr": "text", "multi": True},
                "genres": {"css": "", "attr": "text", "multi": True},
            },
        },
    },
    "server": {
        "host": "127.0.0.1",
        "port": 8770,
        # 对外访问地址（可选）：容器 / NAS 端口映射后，进程内只能看到容器网段，
        # 「设置 → 访问」里的地址会指向 172.17.x.x 这类手机连不上的地址。
        # 在这里填 http://192.168.1.10:8770（或用环境变量 AVM_PUBLIC_URL 覆盖），
        # 设置页就会显示该地址。
        "public_url": "",
        # 访问令牌：为空时自动生成。完整值同时写入 data/access_token.txt（0600），
        # 启动日志只打印掩码，避免令牌泄漏进 docker logs / 日志文件。
        # 设置页默认只显示掩码，查看完整值需再次输入令牌（见 /api/server/reveal-token）。
        "access_token": "",
        # 访问保护（唯一开关）：开启后**所有设备**（含本机 127.0.0.1）都必须用
        # 访问令牌换取会话；关闭则任何能连上的设备都可直接访问（设置页有红字警告）。
        # 不再区分「本机 / 远程」——只有令牌这一个凭据。
        # 旧键名 require_token_remote 会在加载时自动迁移到本键。
        "token_required": True,
        # 信任的反向代理 IP：只有直连来源位于该列表时才解析 X-Forwarded-For，
        # 否则忽略该头（防止伪造 IP 绕过登录限速与审计来源）。
        # NAS 上反代与容器同机时，保持默认即可拿到真实客户端 IP。
        "trusted_proxies": ["127.0.0.1", "::1"],
        # 会话（登录后签发）：空闲超时 / 绝对超时（天，0 = 不过期）
        "session_idle_days": 7,
        "session_abs_days": 30,
        # 会话是否落盘：默认开启 = 以 SHA-256 指纹写入 data/sessions.json（0600），
        # 容器重启 / 升级不掉登录；关闭则仅内存，重启即全部失效。
        "session_persist": True,
        # 登录失败限速：同一 IP 连续失败达到该次数后封禁指定分钟数（0 = 不限制）
        "login_max_fails": 5,
        "login_block_minutes": 15,
        # 是否允许匿名访问 /api/docs 与 /api/openapi.json（默认关闭）
        "expose_docs": False,
        # 跨源白名单：默认空 = 不启用 CORS（同源部署无需 CORS）
        "cors_origins": [],
        # 安全响应头（CSP / nosniff / Referrer-Policy / X-Frame-Options 等）
        "security_headers": True,
        # 出站 HTTPS 是否跳过证书校验（不推荐开启）
        "insecure_skip_verify": False,
        # 两步验证（TOTP）：启用后，用令牌换取会话时还需输入验证器 App 的 6 位码。
        # 注意：以下字段都是凭据或凭据材料，GET /api/config 不会下发（见 app/api.py）。
        "totp_enabled": False,
        "totp_secret": "",        # Base32 密钥
        "totp_last_step": 0,      # 最近一次通过的时间步，用于防重放
        "totp_recovery": [],      # 备用码哈希（一次性，用后即删）
        # 版本更新清单地址。默认指向 GitHub Releases（发版即打 tag 推到 git 即可自动生效）：
        # 后端会按 GitHub 结构解析 tag_name(版本)/html_url(下载页)/body(更新说明)/published_at(日期)。
        # 也可改为自建的版本清单 JSON（含 version/download_url/released/notes）。
        "update_feed": "https://api.github.com/repos/dengji85/avm/releases/latest",
        # 首次启动引导是否已完成（引导结束后置为 True，换浏览器也不会重复弹）
        "setup_done": False,
    },
    # 浏览器接入（在线资源 / 观看上报）。鉴权仍由全局访问令牌 / 事务 API Key 负责，
    # 这里只控制端点是否启用、是否允许自动建片、观看会话的 method 值。
    "ingest": {
        "enabled": True,
        "allow_create": True,
        "watch_method": "extension",
        # 新来源入库后异步做一次轻验证，不阻塞插件上报
        "verify_on_link": True,
        # 插件新建影片后自动刮削一次元数据（已有刮削任务时排队补跑）
        "auto_scrape": True,
        # 播放地址没有签名有效期时，按这个保守时长判定过期（小时）
        "stale_ttl_hours": 6,
        # 主源失效时自动切到下一个可用来源
        "auto_failover": True,
    },
    # 订阅（女优 / 系列）新片提醒。扫描只抓列表页，规则在读取时求值，
    # 因此改规则立即生效、不需要重扫。详见 docs/订阅新片提醒设计.md。
    "subscription": {
        "enabled": True,
        # 定时方式：interval = 按下面的间隔（分钟）跑；cron = 按 5 段表达式定点跑
        "scan_mode": "interval",
        # 5 段：分 时 日 月 周（例：0 8 * * * 每天 8:00；30 9 * * 1-5 工作日 9:30）
        "scan_cron": "0 8 * * *",
        # 关机 / 休眠错过计划时间后，服务启动时补扫一次（关掉则从启动时刻重新计时）
        "catch_up_on_start": True,
        # 定时扫描间隔与抖动（分钟）：避免整点集中请求站点
        "scan_interval_minutes": 360,
        "scan_jitter_minutes": 30,
        # 扫描结束 / 服务启动后，延迟一小会儿再自动探测在线资源（观看站命中即标记）
        "auto_probe": True,
        "auto_probe_delay_seconds": 180,
        "auto_probe_batch": 40,
        # 单目标单轮最多处理条数与翻页上限（增量命中即停）
        "max_items_per_target": 100,
        "max_pages_per_target": 3,
        # 历史补抓：手动触发时放宽翻页与条数（不看连续命中即停）
        "backfill_pages": 12,
        "backfill_items": 500,
        # 在线资源结论的有效期（天）：过期后自动重探，手动检查立即重探
        "probe_ttl_days": 7,
        # 已读超过多少天自动归档（0 = 不自动归档）
        "archive_read_days": 30,
        # 连续命中多少条已知番号就停止翻页（增量扫描）
        "known_streak_stop": 10,
        # 日期缺失时：keep = 保留提醒 / exclude = 直接过滤
        "unknown_date_policy": "keep",
        # 单站连续失败多少次后进入冷却
        "site_cooldown_fails": 3,
        "site_cooldown_minutes": 120,
    },
    # Torznab 资源候选：Prowlarr / Jackett 的标准搜索接口（可选；只展示候选，不代下载）
    "torznab": {
        "enabled": False,
        "url": "",
        "api_key": "",
        "categories": "",
        "limit": 10,
        "timeout": 8,
    },
    "ui": {
        "page_size": 60,
        # 开机自启（仅 Windows 打包版可用；托盘在打包版固定启用，不再提供开关）
        "auto_start": False,
    },
    # 日志与诊断：分类落盘 data/logs/{app,task,error,access}，自动清理，诊断包导出。
    # 高频轮询请求由中间件折叠（同一 GET 在 access_fold_sec 窗口内只记一条 + 汇总）。
    "logs": {
        "enabled": True,
        "level": "INFO",              # INFO / DEBUG（设置页可临时切 DEBUG，重启恢复）
        "keep_days": 14,              # app / task 日志保留天数
        "error_keep_days": 30,        # error 日志保留天数（体积小、价值高）
        "access_keep_days": 3,        # 访问日志保留天数
        "max_file_mb": 10,            # 单文件超过则按序号切分
        "max_total_mb": 200,          # 整个 logs/ 上限，超出从最旧删到 80%
        "capture_access": True,       # 记录 HTTP 访问日志（静态资源 / 健康检查不记）
        "access_fold_sec": 60,        # 同一 GET 请求折叠窗口（秒）
        "access_slow_ms": 1000,       # 超过该耗时（毫秒）的请求每次都记
    },
    # 通知出口：订阅新片 / 扫描完成 / 存储盘掉线 / 后台任务结束推到外部渠道。
    # 渠道配置见 app/notify.py（webhook / bark / ntfy / telegram / wecom / feishu）。
    "notify": {
        "enabled": True,
        "events": {
            "subscription_new": True,
            "scan_done": True,
            "disk_alert": True,
            "task_done": False,
            "backup_done": True,
        },
        "channels": [],
    },
    # 全量备份 / 一键恢复 / 异地备份：destinations 里的 password 属凭据，
    # 不随 GET /config 明文下发；类型 local（本地或网络挂载目录）/ webdav。
    "backup": {
        "auto": {"enabled": False, "cron": "0 3 * * *", "keep": 7},
        "destinations": [],
        # 是否把访问令牌 / API Key / 站点 Cookie 原样打进备份包（默认否：
        # 凭据文件不打进包，config.json 里的密钥字段脱敏成 ***，恢复时保留本机现有值）
        "include_secrets": False,
    },
    # 容量与冷归档：cold_roots 记冷盘根目录（容量视图与离线自检用），
    # snapshot_hour 为每日记录容量快照的小时（-1 = 关闭）。
    "archive": {
        "cold_roots": [],
        "snapshot_hour": 3,
        # 自动冷归档（默认关闭）：按 cron 把规则命中的候选片迁到 target_root（空则用 cold_roots[0]）
        "auto": {
            "enabled": False,
            "cron": "0 4 * * *",
            "target_root": "",
            "mode": "move",
            "days_since_watch": 30,
            "min_rating": 0,
            "min_size_mb": 0,
            "limit": 50,
        },
        # 容量告警：卷空闲低于阈值（百分比 / GB，0 = 关闭）或存储根离线时推 disk_alert
        "alert_free_pct": 0,
        "alert_free_gb": 0,
        "alert_interval_hours": 24,
    },
    # 全量哈希与坏片巡检：enabled 默认关（避免无 ffmpeg 时全库扫描），
    # mode=verify 对比已有基线发现静默损坏，full 顺便跑 ffprobe 容器探测。
    "integrity": {
        "enabled": False,
        "cron": "0 4 * * 0",
        "mode": "verify",
        "notify_on_issues": True,
    },
    "media": {
        # 媒体资源本地落盘目录（相对于 data/，或填绝对路径以支持独立磁盘/迁移）
        "avatar_dir": "avatars",
        "fanart_dir": "fanarts",
        # 是否从刮削源下载并落盘；关闭则仅保留远程 URL，不占本地空间
        "avatar_download": False,
        "fanart_download": True,
        # 竖版海报（poster）取图策略：
        #   face   = 智能定位主体（人脸优先，肤色重心兜底），定位不到退回右侧（默认）
        #   right  = 固定取右侧（人物主视觉常见位置）
        #   center = 居中裁切
        #   fit    = 整图缩进 2:3 画布，空白用模糊背景填充
        "poster_strategy": "face",
        # 是否向 DMM 抓官方竖版海报（真海报，比裁横图清晰）；关掉则只用本地裁切
        "poster_dmm": True,
    },
    # 把刮削结果落盘到影片目录，供 Emby / Jellyfin / Kodi 等外部媒体服务器识别。
    # 定位：**导出能力（兼容层）**，默认关闭；片匣自己的库与播放不依赖它。
    "nfo_export": {
        "enabled": False,
        "write_nfo": True,
        "write_cover": True,
        "write_fanart": True,
        # 是否把精彩时刻标记写入 NFO 的 <chapters>。章节是跳转点、标记是区间，
        # 语义不同且会改变外部播放器的章节列表，因此默认关闭，由用户显式开启。
        "markers_as_chapters": False,
        # numbered = <视频名>-poster.jpg（默认；同目录多部影片不会互相覆盖）
        # plain    = poster.jpg（文件夹型媒体库更贴近 Kodi 推荐）
        "image_naming": "numbered",
        # match-video = <视频名>.nfo（默认）；movie = movie.nfo
        "nfo_naming": "match-video",
        # skip = 已有 NFO 不动（默认，最安全）
        # merge = 只补空字段，保留 <streamdetails> 等本程序不产出的节点
        # overwrite = 整份重写（备份为 .nfo.bak）
        "on_conflict": "skip",
        "backup": True,
        # 5 星评分写到哪个标签：userrating（默认）/ rating / both
        "rating_field": "userrating",
        # NFO 标题口径：default（原样）/ without_code（去掉番号前缀）
        # / code_only（只用番号）/ custom（自定义模板）
        "title_mode": "default",
        # custom 模板占位符：{code} {title} {actress} {actresses} {studio} {series} {date}
        # {actress} 永远只取第一位女优（多女优时最常用）
        "title_template": "{title}",
        # 路径映射（宿主机 ↔ 容器/网盘）：[{"from": "D:/AV", "to": "/media"}]
        "path_map": [],
        # 落盘后是否顺手让 Emby 刷新媒体库（需 emby.enabled）
        "notify_emby": True,
    },
    # Emby 联动：目前只用于「刮削后通知刷新媒体库」，不参与播放与刮削本身。
    "emby": {
        "enabled": False,
        "base_url": "",
        # API Key 是凭据：GET /config 已剥除，前端只显示是否已设置
        "api_key": "",
        # 批量刮削会生成上千次落盘，合并成一次刷新，避免把 Emby 打爆
        "refresh_debounce_sec": 30,
    },
    "plugins": {
        # 女优资料插件开关：{插件id: true/false}。
        # 留空 = 全部启用（详见 plugins/base.enabled_plugins），这样新增插件也开箱可用。
        # 只有用户显式关掉的插件才会被写到这里（值为 false）。
        "enabled": {},
    },
    # 女优资料插件（维基百科）配置
    "wiki": {
        # 抓取时尝试的语言版优先级（日文维基 {{AV女優}} 模板最全，回退中文维基）
        "languages": ["ja", "zh"],
    },
    "ai": {
        # AI 增强（可选）。兼容 OpenAI 协议的任意端点：
        #  - 云端：https://api.openai.com/v1
        #  - 国产/中转：硅基流动、DeepSeek、通义等（同协议）
        #  - 本地 Ollama：http://127.0.0.1:11434/v1 （需先 ollama pull qwen2.5，免 key）
        "enabled": False,
        "base_url": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
        "temperature": 0.4,
        # 单次请求读超时（秒）与失败重试次数；超时/重试只影响体验，不影响正确性
        "timeout": 60,
        "max_retries": 2,
        # 模型池：每项 {name, base_url, api_key, model, kind(cloud/local), temperature,
        #   timeout, max_retries, enabled}。空列表表示沿用上面的单套字段（首次启动会自动
        # 迁移成一条 name=default，之后以 models 为准）。
        "models": [],
        # 默认使用哪个模型（models 里的 name）
        "default_model": "",
        # 批量任务：并发线程数（1-8）与单批 prompt 字符预算（0 = 不限）。
        # 两者都能在 AI 中心按批次临时覆盖，这里是全局默认值。
        "job_concurrency": 2,
        "budget_chars_per_run": 0,
        # 剧情理解优先原文字幕（默认开）：问答/简介用原文轨理解，机翻中文字幕仅作对照
        "prefer_original_sub": True,
        # 用户自定义的 system 提示词：{prompt_id: text}，缺省用内置默认值
        "prompts": {},
        # 问库润色：允许把「问库」的聚合统计摘要（类型 / 数量等，不含文件路径、
        # 视频内容）发给模型组织成自然语言回答。关闭时答案只展示结构化数据。
        # 本地模型（kind=local 或 localhost）不受此开关限制——数据不出本机。
        "insights": False,
        # 子开关：摘要中允许包含女优名（聚合数据里识别性最强的字段）
        "insights_actress": False,
        },
    # 语音对白提取（可选组件，需自行安装 faster-whisper 与模型）
    "asr": {
        # 模型档位：small（快）/ medium（准但慢约 3 倍）
        "model": "small",
        # 语言：automatic 检测在短音频/环境音上很容易跑偏（实测把日语片判成挪威语），
        # 所以默认固定 ja；英文/中文片请自行改成 en / zh
        "language": "ja",
        # 识别档位：accurate（beam=5，默认）/ fast（beam=1，快 2~3 倍）
        "quality": "accurate",
        # 依赖目录（pip --target 的安装位置）。留空则用系统 Python 环境。
        # 例：D:\program my\avm-asr\libs
        "libs_dir": "",
        # 模型根目录，下面放 faster-whisper-small / faster-whisper-medium。
        # 留空则用 data/models。例：D:\program my\avm-asr\models
        "model_dir": "",
        # 临时音轨目录（16k 单声道 wav，约 32KB/秒，提取完自动删）。
        # 留空则放在 data/asr；C 盘紧张时可指到别的盘。
        # 例：D:\program my\avm-asr\tmp
        "tmp_dir": "",
    },
    # 可选扩展组件（ffmpeg / 语音识别依赖，AI 中心 → 扩展组件 里安装）
    "ext": {
        # 组件根目录。留空 = data/ext。组件体积不小（ffmpeg 约 100MB、
        # ASR 依赖约 170MB），C 盘紧张可指到别的盘。例：D:\program my\avm-ext
        "dir": "",
        # 语音识别依赖预打包 zip 的下载地址。留空用内置发布页地址；
        # 自建镜像源 / 离线分发的用户可指向自己的地址。
        "asr_libs_url": "",
    },
    # 隐私保护（桌面 / 大屏场景）：离开电脑时自动遮挡，避免"忘记关"的尴尬
    "privacy": {
        # 空闲自动锁定（分钟）：无操作达到该时长后遮挡全部内容并暂停播放；0 = 关闭。
        # 正在播放视频时不算空闲（看片中途不会被锁）。
        "idle_lock_minutes": 30,
        # 遮挡后用什么解锁（只有两种，都要主动输入，点击即解锁已移除）：
        #   pin   = 快速解锁码（4~6 位，PBKDF2 存哈希；高频场景用）
        #   token = 访问令牌（兜底方式始终可用，不受本设置影响）
        # 旧值 click 会在加载时自动迁移（有解锁码 → pin，否则 → token）。
        "lock_unlock": "token",
        # 快速解锁码的 PBKDF2-HMAC-SHA256 哈希（设置页写入，不存明文；空 = 未设置）
        "pin_hash": "",
        # 未设解锁码时，用访问令牌解锁的累计次数（用于前端提示「设个解锁码」）
        "token_unlocks": 0,
        # 紧急遮挡（"老板键"）快捷键：任意界面按下立即遮挡 + 静音，再按一次恢复
        "panic_key": "Ctrl+Shift+H",
        # 页面标题中性化：标题固定为品牌名，不显示影片信息
        "neutral_title": True,
        # 浏览器标题的自定义后缀（混淆 / 防窥）：最终标题为「片匣 - <后缀>」，
        # 留空则只显示品牌名。用于任务栏 / 标签页被旁人扫到时不起疑。
        "site_subtitle": "",
        # 切换到其他标签页 / 最小化时自动暂停播放，避免声音外泄
        "pause_when_hidden": True,
        # 启动即遮挡：打开页面先显示遮挡层，需手动解锁
        "lock_on_start": False,
    },
    # 文件名推导标签（与刮削元数据分开，带置信度，可被用户忽略）
    "tags": {
        # 扫描 / 回填时是否根据文件名生成标签
        "derive_enabled": True,
        # 低于该置信度（0-100）的推导结果不入库，避免低频误报淹没标签
        "min_confidence": 30,
        # 单条内置规则覆盖，如 {"sub_cn": {"enabled": false}, "ltx_ai": {"confidence": 70}}
        "rules": {},
        # 追加 / 覆盖国产厂牌词表：{"文件名里的词": "标签名"}
        "extra_studios": {},
        # 追加 / 覆盖国产番号前缀：{"XK": "星空传媒"}；按「前缀 + 数字」边界匹配
        "extra_codes": {},
    },
}


def ensure_dirs() -> None:
    # 注意：不能调用 load_config()（否则会再次触发 ensure_dirs 造成递归）。
    # 仅创建固定默认目录；自定义 media 目录在运行时由 avatar_dir()/fanart_dir() 按需创建。
    for d in (DATA_DIR, COVER_DIR, AVATAR_DIR, FANART_DIR, REMUX_DIR):
        d.mkdir(parents=True, exist_ok=True)


def _migrate_online_sites(sites: Any) -> List[Dict[str, Any]]:
    """补齐早期保存的预设站点缺失的 lower（番号大小写）/ kind（站点类别）字段。

    最早一批预设没有 lower 字段，导致 JavBus / 123av / Jable 这类要求小写番号的
    站点被拼成大写番号、打开即 404。这里按 id 比对预设表只补缺失字段，
    不覆盖用户自定义的名称/链接/排序；非预设站点原样保留。

    kind 缺省补 meta（元数据站）：宁可少探测，也不把陌生站点当成「有资源」的证据；
    用户可在设置里改成「在线观看」。
    """
    if not isinstance(sites, list):
        return []
    preset_lower = {s["id"]: bool(s.get("lower")) for s in DEFAULT_ONLINE_SITES}
    preset_kind = {s["id"]: s.get("kind") or "meta" for s in DEFAULT_ONLINE_SITES}
    out: List[Dict[str, Any]] = []
    for s in sites:
        if not isinstance(s, dict):
            continue
        item = dict(s)
        pid = item.get("id")
        if pid in preset_lower and "lower" not in item:
            item["lower"] = preset_lower[pid]
        if not item.get("kind"):
            item["kind"] = preset_kind.get(pid, "meta")
        out.append(item)
    return out


def _deep_merge(base: Any, patch: Any) -> Any:
    """把 patch 合并进 base（不修改入参），dict 递归合并，其余直接覆盖。"""
    if isinstance(base, dict) and isinstance(patch, dict):
        out = dict(base)
        for k, v in patch.items():
            out[k] = _deep_merge(base.get(k), v) if k in base else copy.deepcopy(v)
        return out
    return copy.deepcopy(patch)


def _migrate_legacy(cfg: Dict[str, Any]) -> bool:
    """就地迁移旧配置键，返回是否发生过改动（改动才落盘）。

    - `server.local_bypass`：已删除的「本机免令牌」，直接丢弃
    - `server.require_token_remote` → `server.token_required`：改名，值保持
    - `privacy.lock_unlock = click`：该模式已移除，按是否设过解锁码迁移到 pin / token
    """
    changed = False
    server = cfg.get("server")
    if isinstance(server, dict):
        if "local_bypass" in server:
            server.pop("local_bypass", None)
            changed = True
        if "require_token_remote" in server:
            old = server.pop("require_token_remote")
            if "token_required" not in server:
                server["token_required"] = bool(old)
            changed = True
    privacy = cfg.get("privacy")
    if isinstance(privacy, dict):
        mode = str(privacy.get("lock_unlock") or "token")
        if mode not in ("pin", "token"):
            privacy["lock_unlock"] = "pin" if (privacy.get("pin_hash") or "").strip() else "token"
            changed = True
    ai = cfg.get("ai")
    if isinstance(ai, dict):
        # 单套模型配置 → 模型池（只迁移一次；迁移后 models 非空就不再动）
        models = ai.get("models")
        if not isinstance(models, list) or not models:
            base_url = str(ai.get("base_url") or "").strip()
            if base_url and str(ai.get("model") or "").strip():
                is_local = ("127.0.0.1" in base_url) or ("localhost" in base_url)
                ai["models"] = [{
                    "name": "default",
                    "base_url": base_url,
                    "api_key": str(ai.get("api_key") or ""),
                    "model": str(ai.get("model") or ""),
                    "temperature": ai.get("temperature", 0.4),
                    "timeout": ai.get("timeout", 60),
                    "max_retries": ai.get("max_retries", 2),
                    "kind": "local" if is_local else "cloud",
                    "enabled": bool(ai.get("enabled", False)),
                }]
                ai["default_model"] = "default"
                changed = True
        names = [str(m.get("name") or "") for m in (ai.get("models") or [])
                 if isinstance(m, dict)]
        if names and str(ai.get("default_model") or "") not in names:
            ai["default_model"] = names[0]
            changed = True
    # 在线字幕源扩容（OpenSubtitles / ASSRT / 自定义）：旧配置里 providers 只有
    # 两源，deep merge 不会覆盖已有数组，升级后新源会一直不启用。这里补齐一次并
    # 打标记，之后用户可以自由增删，不再被改回去。
    sub = cfg.get("subtitles")
    if isinstance(sub, dict) and not sub.get("sources_migrated_v2"):
        providers = [str(x) for x in (sub.get("providers") or [])]
        for name in ("opensubtitles", "assrt", "custom"):
            if name not in providers:
                providers.append(name)
        sub["providers"] = providers
        sub["sources_migrated_v2"] = True
        changed = True

    # 代理收敛：旧版分系统代理（scraper.proxy / stream.upstream_proxy / subtitles.proxy）
    # 合并进全局 network.proxy（全局为空时才搬），随后删除这些隐藏覆盖键 ——
    # 否则老配置里残留的值会在界面上看不到、却悄悄覆盖「通用 → 网络」里的代理。
    net = cfg.get("network")
    if not isinstance(net, dict):
        net = {}
        cfg["network"] = net
    if not str(net.get("proxy") or "").strip():
        for sec_name, key in (("scraper", "proxy"), ("stream", "upstream_proxy"), ("subtitles", "proxy")):
            sec = cfg.get(sec_name)
            if isinstance(sec, dict):
                val = str(sec.get(key) or "").strip()
                if val:
                    net["proxy"] = val
                    changed = True
                    break
    # 清理已删除的无用键（deep merge 会把用户旧 config.json 里的残留带回来）
    for sec_name, keys in (
        ("scraper", ("proxy",)),
        ("stream", ("upstream_proxy",)),
        ("subtitles", ("proxy",)),
        ("library", ("follow_symlinks",)),
        ("subscription", ("resource_providers", "resource_timeout")),
        ("ui", ("default_sort",)),
        ("server", ("open_browser", "exposure")),
        ("emby", ("user_id", "refresh_mode")),
    ):
        sec = cfg.get(sec_name)
        if isinstance(sec, dict):
            for k in keys:
                if k in sec:
                    sec.pop(k, None)
                    changed = True
    return changed


def load_config(refresh: bool = False) -> Dict[str, Any]:
    global _CACHE
    with _LOCK:
        if _CACHE is not None and not refresh:
            return copy.deepcopy(_CACHE)
        ensure_dirs()
        data: Dict[str, Any] = {}
        if CONFIG_PATH.exists():
            try:
                data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except Exception:
                backup = CONFIG_PATH.with_suffix(".bak.json")
                try:
                    CONFIG_PATH.replace(backup)
                except Exception:
                    pass
                data = {}
        merged = _deep_merge(DEFAULT_CONFIG, data)
        # 常用站点：未配置过时由 DEFAULT_CONFIG 提供预设；已保存的走补齐逻辑。
        # 用户若手动删空了站点列表（空数组），这里保持为空，不再填回预设。
        merged["online_sites"] = _migrate_online_sites(merged.get("online_sites"))
        # 旧键迁移（单一令牌 / 隐私锁两态）：只在确有改动时写回一次
        migrated = _migrate_legacy(merged)
        _CACHE = merged
        if migrated or not CONFIG_PATH.exists():
            _write(merged)
        return copy.deepcopy(merged)


def _write(cfg: Dict[str, Any]) -> None:
    ensure_dirs()
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_PATH)
    # config.json 内含访问令牌与 TOTP 密钥明文，权限须与访问令牌文件一致（0600）：
    # 否则同机低权限进程可直接读走密钥，绕过两步验证。Windows 上 chmod 语义有限，
    # 失败静默跳过（与 token / sessions / api_keys 文件同一处理方式）。
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except Exception:
        pass


def save_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    global _CACHE
    with _LOCK:
        merged = _deep_merge(DEFAULT_CONFIG, cfg)
        _write(merged)
        _CACHE = merged
        return copy.deepcopy(merged)


def update_config(patch: Dict[str, Any]) -> Dict[str, Any]:
    """局部更新配置并落盘，返回完整配置。"""
    with _LOCK:
        current = load_config()
        return save_config(_deep_merge(current, patch))


def public_config(cfg: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """返回可下发给前端的配置副本：剥离所有凭据字段，绝不返回明文。

    与 ``GET /api/config`` 的约定一致：密钥要么不出现在这里，要么只通过
    专用接口回传掩码 / 状态。AI agent 的 ``settings_search`` 也复用同一份
    脱敏结果，避免两处规则漂移。
    """
    data = copy.deepcopy(cfg if cfg is not None else load_config(refresh=True))
    privacy = data.get("privacy")
    if isinstance(privacy, dict):
        privacy.pop("pin_hash", None)
    server = data.get("server")
    if isinstance(server, dict):
        for field in ("access_token", "totp_secret", "totp_recovery", "totp_last_step"):
            server.pop(field, None)
    emby_section = data.get("emby")
    if isinstance(emby_section, dict):
        emby_section.pop("api_key", None)
    metatube = data.get("metatube")
    if isinstance(metatube, dict):
        metatube.pop("token", None)
    ai_section = data.get("ai")
    if isinstance(ai_section, dict):
        ai_section.pop("api_key", None)
        for m in (ai_section.get("models") or []):
            if isinstance(m, dict):
                m.pop("api_key", None)
    subtitles = data.get("subtitles")
    if isinstance(subtitles, dict):
        subtitles.pop("opensubtitles_key", None)
        subtitles.pop("assrt_token", None)
        for s in (subtitles.get("custom_sources") or []):
            if isinstance(s, dict):
                s.pop("headers", None)
    torznab = data.get("torznab")
    if isinstance(torznab, dict):
        torznab["has_key"] = bool(torznab.pop("api_key", None))
    # 通知渠道里 url / token / key 都是凭据（webhook 地址带 key），走专用接口脱敏
    notify = data.get("notify")
    if isinstance(notify, dict):
        notify.pop("channels", None)
    # 异地备份目标的密码绝不下发明文；只回传「是否已设置」供 UI 显示
    backup = data.get("backup")
    if isinstance(backup, dict):
        for dest in (backup.get("destinations") or []):
            if isinstance(dest, dict):
                dest["has_password"] = bool(dest.pop("password", None))
    return data


def current_access_token() -> str:
    """当前生效的访问令牌（环境变量优先，其次配置文件），不生成、不落盘。

    中间件每个请求都要比对令牌，不能用 ensure_access_token()（它会写文件）；
    同时必须尊重 AVM_ACCESS_TOKEN —— 否则容器用环境变量预设令牌时，
    `?token=` 链接与 X-Access-Token 头会全部失效（配置里是空串）。
    """
    env = os.environ.get("AVM_ACCESS_TOKEN", "").strip()
    if env:
        return env
    try:
        return str((load_config().get("server") or {}).get("access_token") or "").strip()
    except Exception:
        return ""


def session_cookie_name() -> str:
    """会话 Cookie 名，按实例区分。

    Cookie 以**主机名**为作用域、**不区分端口**：同一台机器上同时跑开发实例
    （8770）与容器（8771）时，两个实例若都用 `avm_session`，后登录的那个会覆盖
    前一个的会话 Cookie，而两者的会话存储互不相通 —— 表现就是「刷新 / 打开播放
    时随机又要求输入令牌」。这里用数据目录派生的短哈希做后缀，天然互不干扰。

    也可用环境变量 AVM_COOKIE_NAME 显式指定（多实例共用同一数据目录时用得上）。
    """
    env = os.environ.get("AVM_COOKIE_NAME", "").strip()
    if env:
        return env
    import hashlib
    try:
        seed = str(DATA_DIR.resolve())
    except Exception:
        seed = str(DATA_DIR)
    return "avm_session_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]


def public_base_url() -> str:
    """返回对外访问地址（不带尾斜杠），未配置时返回 ""。

    容器 / NAS 经端口映射时，进程内探测到的只是容器网段地址，手机连不上。
    因此对外地址只能由外部显式告知：优先环境变量 AVM_PUBLIC_URL，
    其次配置项 server.public_url；都为空则沿用自动探测。
    """
    val = os.environ.get("AVM_PUBLIC_URL", "").strip()
    if not val:
        try:
            val = str((load_config().get("server") or {}).get("public_url") or "").strip()
        except Exception:
            val = ""
    return val.rstrip("/")


def ensure_access_token() -> str:
    """启动时确保存在一个访问令牌：若配置为空则生成一个随机令牌并落盘。

    返回当前生效的令牌。所有设备（含本机）都用它换取会话（推荐），
    或直接携带令牌（兼容脚本与旧客户端）；本机不再免令牌。

    容器 / NAS 部署可用环境变量 AVM_ACCESS_TOKEN 预设，避免首次启动还要翻日志找令牌。
    完整令牌同时写入 data/access_token.txt（权限 0600），启动日志只打印掩码。
    """
    env_tok = os.environ.get("AVM_ACCESS_TOKEN", "").strip()
    tok = env_tok
    if not tok:
        cfg = load_config()
        tok = (cfg.get("server", {}).get("access_token") or "").strip()
        if not tok:
            import secrets
            tok = secrets.token_urlsafe(24)
            update_config({"server": {"access_token": tok}})
    write_token_file(tok)
    return tok


def write_token_file(tok: str) -> None:
    """把完整令牌写入 data/access_token.txt（权限 0600），便于容器 / NAS 用户取用。"""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        path = TOKEN_FILE
        if path.exists():
            try:
                if path.read_text(encoding="utf-8").strip() == str(tok):
                    return
            except Exception:
                pass
        path.write_text(str(tok) + "\n", encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
    except Exception:
        pass


def mask_token(tok: str) -> str:
    """令牌掩码（首尾各留 4 位），用于日志与远程接口展示。"""
    t = str(tok or "")
    if len(t) <= 8:
        return "*" * len(t)
    return "%s******%s" % (t[:4], t[-4:])


def outbound_verify_tls() -> bool:
    """出站 HTTPS 是否校验服务器证书（server.insecure_skip_verify 的反相）。

    默认 **True（严格校验）**。只有用户在配置里显式写了
    ``server.insecure_skip_verify = true`` 才返回 False —— 该开关是给
    「目标站证书过期 / 自签 / 本地代理做了 TLS 中间人」这类确实校验不过的场景
    留的逃生口，打开等于放弃出站连接的中间人防护，不建议长期开启。

    读取失败（配置损坏等）时一律按「校验」处理，避免静默降级。
    """
    try:
        return not bool((load_config().get("server") or {}).get("insecure_skip_verify"))
    except Exception:
        return True


def outbound_ssl_context():
    """出站请求用的 SSLContext（供 urllib 使用）。

    与 requests 的 ``verify=outbound_verify_tls()`` 共用同一开关，
    保证「图片下载 / 刮削 / 维基插件」三处出站行为一致。
    """
    import ssl

    ctx = ssl.create_default_context()
    if not outbound_verify_tls():
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def roots_to_scan(cfg: Dict[str, Any] | None = None) -> list:
    """返回需要扫描的根目录列表，兼容旧字段 roots / 新字段 paths。"""
    cfg = cfg or load_config()
    paths = cfg.get("library", {}).get("paths") or cfg.get("library", {}).get("roots") or []
    return [str(p) for p in paths if p]


def video_exts(cfg: Dict[str, Any] | None = None) -> list:
    """返回视频扩展名列表，兼容 video_extensions / video_exts。"""
    cfg = cfg or load_config()
    exts = cfg.get("library", {}).get("video_extensions") or cfg.get("library", {}).get("video_exts") or []
    return list(exts)


def markers_cfg(cfg: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """精彩时刻预览配置（与默认值合并）。老 config.json 没有这一节，读默认值即可。"""
    cfg = cfg or load_config()
    merged = copy.deepcopy(DEFAULT_CONFIG.get("markers") or {})
    got = cfg.get("markers")
    if isinstance(got, dict):
        merged.update({k: v for k, v in got.items() if v is not None})
    return merged


def nfo_export_cfg(cfg: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """NFO/封面落盘配置（与 DEFAULT_CONFIG["nfo_export"] 合并，容错缺字段）。

    老版本 config.json 没有这一节，直接读默认值即可，无需迁移。
    """
    cfg = cfg or load_config()
    merged = copy.deepcopy(DEFAULT_CONFIG.get("nfo_export") or {})
    got = cfg.get("nfo_export")
    if isinstance(got, dict):
        merged.update({k: v for k, v in got.items() if v is not None})
    return merged


def metatube_cfg(cfg: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """MetaTube 刮削引擎配置（与默认值合并）。老 config.json 没有这一节，读默认值即可。"""
    cfg = cfg or load_config()
    merged = copy.deepcopy(DEFAULT_CONFIG.get("metatube") or {})
    got = cfg.get("metatube")
    if isinstance(got, dict):
        merged.update({k: v for k, v in got.items() if v is not None})
    return merged


def emby_cfg(cfg: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """Emby 联动配置（与默认值合并）。"""
    cfg = cfg or load_config()
    merged = copy.deepcopy(DEFAULT_CONFIG.get("emby") or {})
    got = cfg.get("emby")
    if isinstance(got, dict):
        merged.update({k: v for k, v in got.items() if v is not None})
    return merged
