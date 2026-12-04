"""运行平台的集中配置：所有可调数值只在这里定义。"""

import ipaddress
import os
from pathlib import Path

# -- 服务 ---------------------------------------------------------------
HOST = "127.0.0.1"
PORT = int(os.environ.get("PLATFORM_PORT") or 8680)

# 访问控制只认来源 IP 白名单，不校验端口；每项可以是单地址或 CIDR。
ALLOWED_IPS = ["127.0.0.1", "::1"]
_NETWORKS = [ipaddress.ip_network(item, strict=False) for item in ALLOWED_IPS]


def ip_allowed(host):
    """来源 IP 是否在白名单里；非法地址一律拒绝。"""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(address in network for network in _NETWORKS)


# -- 目录 ---------------------------------------------------------------
_BASE_DIR = Path(__file__).resolve().parent

# 图定义（flow.json + plugins/ + meta.json）
_DEFAULT_DATA_DIR = _BASE_DIR / "data"
DATA_DIR = Path(os.environ.get("PLATFORM_DATA_DIR") or _DEFAULT_DATA_DIR)
GRAPHS_DIR = DATA_DIR / "graphs"

# 运行记录：每图一个目录，一次运行一个 <run_id>.json（run_log 钩子写，读取方只读）
RUNS_DIR = DATA_DIR / "runs"

# 保留策略：读取方（wfplatform.runs）据此删整份旧文件，写者不管清理
RUN_LOG_RETENTION_DAYS = 90
RUN_LOG_MAX_RECORDS = 5000


def _run_log_hook():
    """日志钩子路径：环境变量给了就照用，空串表示关日志，否则取仓库自带的。"""
    override = os.environ.get("PLATFORM_RUN_LOG_HOOK")
    if override is None:
        return _BASE_DIR.parent / "hooks" / "run_log"
    return Path(override) if override.strip() else None


# 平台与钩子唯一的耦合点：这个路径 + 下面三个 -e 变量 + 记录格式（契约 §9.8 / §10）
RUN_LOG_HOOK = _run_log_hook()

# 每张图一个工作区，图里用 ${workspace} 读写用户数据
_DEFAULT_WORKSPACE_DIR = _BASE_DIR / "workspace"
WORKSPACE_DIR = Path(
    os.environ.get("PLATFORM_WORKSPACE_DIR") or _DEFAULT_WORKSPACE_DIR
)

# -- 资源与超时 ----------------------------------------------------------
MAX_GRAPHS = 16
INIT_TIMEOUT = 60  # 秒，子进程初始化
RUN_TIMEOUT = 300  # 秒，单次执行
WORKER_STOP_TIMEOUT = 5  # 秒，正常停止子进程的宽限

# -- 结果上限（平台对整份 wire 响应兜底） --------------------------------
RESULT_MAX_ROWS = 100
RESULT_MAX_BYTES = 1_000_000

# -- zip 包上限 ----------------------------------------------------------
MAX_ZIP_BYTES = 20 * 1024 * 1024
MAX_ZIP_MEMBERS = 500
MAX_UNPACKED_BYTES = 100 * 1024 * 1024
