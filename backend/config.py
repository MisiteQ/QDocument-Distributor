"""
QDD - Configuration management
Persists user settings (scan dir, upload dir, keyword rules) to a JSON file.
"""
import json
import os
from pathlib import Path

# Backend root dir (this file's directory)
BASE_DIR = Path(__file__).resolve().parent

# 数据目录（配置 / 用户 / 扫描缓存）。
# - Windows 直跑：不设环境变量，落在程序目录，行为与旧版一致。
# - 飞牛 fpk：cmd/main 通过 QDD_DATA_DIR 指向 ${TRIM_PKGVAR}/data，
#   升级 / 重装不会覆盖用户配置与扫描结果。
_DATA_ENV = os.environ.get("QDD_DATA_DIR", "").strip()
DATA_DIR = Path(_DATA_ENV) if _DATA_ENV else BASE_DIR
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass

CONFIG_PATH = DATA_DIR / "qdd_config.json"

# Default file-type mapping (extension -> category)
DEFAULT_TYPE_MAP = {
    "文档": [".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
            ".txt", ".md", ".csv", ".rtf", ".odt", ".wps", ".et", ".dps"],
    "图片": [".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg",
            ".tiff", ".ico", ".raw", ".heic"],
    "视频": [".mp4", ".avi", ".mkv", ".mov", ".wmv", ".flv", ".webm",
            ".m4v", ".ts", ".rmvb"],
    "音频": [".mp3", ".wav", ".flac", ".aac", ".ogg", ".wma", ".m4a"],
    "压缩包": [".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz"],
    "代码": [".py", ".js", ".ts", ".vue", ".jsx", ".tsx", ".java", ".go",
            ".c", ".cpp", ".h", ".cs", ".php", ".rb", ".rs", ".sh",
            ".bat", ".ps1", ".json", ".xml", ".yml", ".yaml", ".html",
            ".css", ".sql"],
    "安装包": [".exe", ".msi", ".apk", ".deb", ".rpm", ".dmg", ".pkg"],
}

# 内置关键词分类规则（按顺序匹配，命中即归此类）。
# 用户可在管理面板增删改；配置文件里该字段为空/缺失时自动补回这套默认值。
DEFAULT_KEYWORD_RULES = [
    {"name": "合同", "keywords": ["合同", "协议", "承诺书", "意向书", "补充协议",
                                   "合同书", "协议书", "框架协议", "合作协议",
                                   "采购合同", "服务合同", "租赁合同", "承包合同"]},
    {"name": "证书", "keywords": ["证书", "资质", "执照", "许可证", "备案",
                                   "毕业证", "学位证", "资格证", "合格证", "奖章",
                                   "职称", "荣誉", "先进", "证明", "证件",
                                   "安全员", "工程师", "管理师"]},
    {"name": "发票", "keywords": ["发票", "收据", "开票", "税票", "报销单"]},
    {"name": "身份证", "keywords": ["身份证", "户口", "户口本", "出生证明", "户籍"]},
    {"name": "标书方案", "keywords": ["标书", "投标", "竞标", "招标文件", "投标书",
                                       "应标", "商务标", "技术标", "投标文件",
                                       "实施方案", "技术方案", "作业方案", "运营方案",
                                       "投标报价", "方案", "策划"]},
    {"name": "测算预算", "keywords": ["测算", "预算", "决算", "成本", "单价",
                                       "报价", "费用", "预算表", "成本核算",
                                       "资金", "造价", "价格", "报价单", "费用表"]},
    {"name": "请示汇报", "keywords": ["请示", "汇报", "报告", "总结", "申请",
                                       "签报", "工作报告", "汇报材料", "工作总结",
                                       "请示报告", "情况说明", "呈报", "答复"]},
    {"name": "表格台账", "keywords": ["表格", "台账", "清单", "汇总表", "明细表",
                                       "统计表", "登记表", "花名册", "记录表",
                                       "台账表", "明细", "清单表", "表册"]},
    {"name": "会议纪要", "keywords": ["纪要", "会议", "会议记录", "会商",
                                       "会议纪要", "座谈会", "议事"]},
    {"name": "通知公告", "keywords": ["通知", "公告", "函", "通知单", "公示",
                                       "通报", "函件", "告知书"]},
    {"name": "车辆设备", "keywords": ["车辆", "设备", "机械", "洒水车", "扫路车",
                                       "洗扫车", "车辆使用", "环卫车", "垃圾车",
                                       "清运车", "转运车", "车辆台账", "设备台账",
                                       "维修", "保养"]},
    {"name": "考核验收", "keywords": ["考核", "检查", "巡查", "督查", "验收",
                                       "考核表", "检查表", "评分", "测评",
                                       "验收报告", "绩效考核"]},
    {"name": "现场图片", "keywords": ["现场", "照片", "实景", "打卡", "图片",
                                       "影像", "拍摄"]},
    {"name": "招标采购", "keywords": ["招标", "采购", "中标", "竞价", "招标公告",
                                       "中标通知书", "采购计划", "询价", "比价",
                                       "供应商"]},
    {"name": "专利证书", "keywords": ["专利", "商标", "著作权", "版权", "发明",
                                       "实用新型", "外观设计"]},
]

DEFAULT_CONFIG = {
    "scan_root": "",          # 兼容字段：单个扫描根目录（已迁移到 scan_roots）
    "scan_roots": [],         # 多个扫描根目录
    "upload_dir": "",         # 上传目录（独立）
    "api_token": "",          # 访问令牌（非空则启用鉴权）
    "type_map": DEFAULT_TYPE_MAP,
    "keyword_rules": DEFAULT_KEYWORD_RULES,
    "scan_depth": 0,          # 0 = 不限制深度
    "exclude_hidden": True,
    "scan_upload": True,      # 是否把上传目录也纳入扫描
    "scan_interval_hours": 3.0,  # 后台自动扫描间隔（小时），0 = 关闭自动扫描
    "web_port": 9585,         # 网页直连端口（局域网 / 公网转发 / 自建代理访问），0 = 关闭直连
}


def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            # merge with defaults (fill missing keys)
            merged = {**DEFAULT_CONFIG, **cfg}
            merged["type_map"] = {**DEFAULT_TYPE_MAP, **cfg.get("type_map", {})}
            # keyword_rules 为空/缺失时补回内置默认规则（首次部署、误清空均可恢复）
            if not merged.get("keyword_rules"):
                merged["keyword_rules"] = json.loads(json.dumps(DEFAULT_KEYWORD_RULES))
            # migrate legacy single scan_root -> scan_roots
            if not merged.get("scan_roots") and merged.get("scan_root", "").strip():
                merged["scan_roots"] = [merged["scan_root"]]
            return merged
        except Exception:
            pass
    return json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy


def get_scan_roots(cfg: dict) -> list:
    """Effective scan roots: configured dirs + (optionally) the upload dir."""
    roots = [r.strip() for r in cfg.get("scan_roots", []) if r and r.strip()]
    if cfg.get("scan_upload", True):
        up = (cfg.get("upload_dir") or "").strip()
        if up and up not in roots:
            roots.append(up)
    return roots


def save_config(cfg: dict) -> None:
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def classify_by_type(ext: str, type_map: dict) -> str:
    """Return category name for a given extension (lowercase with dot)."""
    ext = ext.lower()
    for cat, exts in type_map.items():
        if ext in [e.lower() for e in exts]:
            return cat
    return "其他"


def classify_by_keywords(filename: str, rules: list) -> str | None:
    """Return keyword category name if any rule matches, else None."""
    fn = filename.lower()
    for rule in rules:
        for kw in rule.get("keywords", []):
            if kw.lower() in fn:
                return rule["name"]
    return None
