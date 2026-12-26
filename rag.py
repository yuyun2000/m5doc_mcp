import json
import re
import requests
import os
import logging
import time
import threading
import unicodedata
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from volcengine.auth.SignerV4 import SignerV4
from volcengine.base.Request import Request
from volcengine.Credentials import Credentials

# 创建专门的日志记录器
logger = logging.getLogger('m5doc_rag')


# 加载配置文件
def load_config():
    """从配置文件加载敏感信息"""
    config_path = Path(__file__).parent / "config.json"
    if not config_path.exists():
        raise FileNotFoundError(
            f"配置文件不存在: {config_path}\n"
            "请复制 config.example.json 为 config.json 并填入正确的密钥信息"
        )
    
    with open(config_path, 'r', encoding='utf-8') as f:
        config = json.load(f)
    
    return config['volcengine']

# 加载配置
_config = load_config()
ak = _config['ak']
sk = _config['sk']
g_knowledge_base_domain = _config['knowledge_base_domain']
REQUEST_TIMEOUT = _config['request_timeout']
CONNECT_TIMEOUT = _config.get('connect_timeout', min(5, REQUEST_TIMEOUT))
READ_TIMEOUT = _config.get('read_timeout', REQUEST_TIMEOUT)
MAX_RETRIES = _config.get('max_retries', 2)
POOL_CONNECTIONS = _config.get('pool_connections', 32)
POOL_MAXSIZE = _config.get('pool_maxsize', 64)
INTERNAL_WORKERS = _config.get('internal_workers', 64)
KNOWLEDGE_BASE_NAME = _config['knowledge_base_name']
PROJECT = _config['project']
REGION = _config['region']
SERVICE = _config['service']
DEFAULT_RESULT_LIMIT = 10
PRODUCT_TIEBREAK = _config.get("product_tiebreak", True)


def create_http_session():
    retry = Retry(
        total=MAX_RETRIES,
        connect=MAX_RETRIES,
        read=MAX_RETRIES,
        status=MAX_RETRIES,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["POST"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(
        pool_connections=POOL_CONNECTIONS,
        pool_maxsize=POOL_MAXSIZE,
        max_retries=retry,
        pool_block=True,
    )
    session = requests.Session()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


thread_local = threading.local()
internal_executor = ThreadPoolExecutor(
    max_workers=INTERNAL_WORKERS,
    thread_name_prefix="m5doc-rag",
)


def get_http_session():
    session = getattr(thread_local, "http_session", None)
    if session is None:
        session = create_http_session()
        thread_local.http_session = session
    return session

def prepare_request(method, path, params=None, data=None, doseq=0):
    """
    准备火山引擎API请求
    
    参数:
        method (str): HTTP方法
        path (str): API路径
        params (dict, optional): URL参数
        data (dict, optional): 请求体数据
        doseq (int, optional): 序列化参数选项
        
    返回:
        Request: 构建好的请求对象
    """
    if params:
        for key in params:
            if (
                isinstance(params[key], int)
                or isinstance(params[key], float)
                or isinstance(params[key], bool)
            ):
                params[key] = str(params[key])
            elif isinstance(params[key], list):
                if not doseq:
                    params[key] = ",".join(params[key])
    r = Request()
    r.set_shema("http")
    r.set_method(method)
    r.set_connection_timeout(REQUEST_TIMEOUT)
    r.set_socket_timeout(REQUEST_TIMEOUT)
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json; charset=utf-8",
        "Host": g_knowledge_base_domain,
    }
    r.set_headers(headers)
    if params:
        r.set_query(params)
    r.set_host(g_knowledge_base_domain)
    r.set_path(path)
    if data is not None:
        r.set_body(json.dumps(data))
    credentials = Credentials(ak, sk, SERVICE, REGION)
    SignerV4.sign(r, credentials)
    return r

def create_type_filter(type_values):
    """
    创建基于type字段的过滤器
    参数:
        type_values (list): 要过滤的type值列表 [1,2,3,4]
    返回:
        dict: type_filter字典
    """
    if not type_values:
        return None
    return {
        "op": "must",
        "field": "type",
        "conds": type_values
    }

def search_knowledge_documents(query, limit_num=10, type_filter=None):
    """
    调用知识库接口，根据query进行检索（统一在一个知识库中检索）
    
    参数:
        query (str): 用户查询文本
        limit_num (int): 限制返回文本的数量
        type_filter (dict): 基于type字段的过滤条件
        
    返回:
        str: 知识库的检索结果（JSON格式字符串）
    """
    method = "POST"
    path = "/api/knowledge/collection/search_knowledge"
    start_time = time.monotonic()
    
    # 构建基础请求参数（统一使用一个知识库）
    request_params = {
        "project": PROJECT,
        "name": KNOWLEDGE_BASE_NAME,  # 统一使用结构化知识库
        "query": query,
        "limit": limit_num,
        "pre_processing": {
            "need_instruction": True,
            "return_token_usage": True,
            "messages": [
                {"role": "system", "content": ""},
                {"role": "user", "content": query}
            ],
            "rewrite": False
        },
        "dense_weight": 0.5,
        "post_processing": {
            "get_attachment_link": True,
            # Volcengine rerank is intentionally disabled; M5Doc ranks the
            # returned blocks with JEV (or the local fallback ranker).
            "rerank_switch": False,
            "chunk_group": True
        }
    }
    
    # 如果有type过滤条件，则添加到query_param中
    if type_filter:
        request_params["query_param"] = {
            "doc_filter": type_filter
        }
    
    info_req = prepare_request(method=method, path=path, data=request_params)
    try:
        rsp = get_http_session().request(
            method=info_req.method,
            url=f"http://{g_knowledge_base_domain}{info_req.path}",
            headers=info_req.headers,
            data=info_req.body,
            timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
        )
        rsp.raise_for_status()
        logger.info(
            "knowledge request ok: query_len=%s limit=%s elapsed=%.2fs",
            len(query),
            limit_num,
            time.monotonic() - start_time,
        )
        return rsp.text
    except requests.RequestException as exc:
        logger.error(
            "knowledge request failed: query_len=%s limit=%s elapsed=%.2fs error_type=%s",
            len(query),
            limit_num,
            time.monotonic() - start_time,
            type(exc).__name__,
        )
        raise


def _normalize_label(text):
    return unicodedata.normalize("NFKC", text).casefold().strip().replace("\u2010", "-")


def _product_labels(content):
    """只识别产品片段的开头两行，不从正文、标题或附件推断所属产品。"""
    lines = content[:360].split("\n", 2)
    if len(lines) < 2 or len(lines[0]) > 100 or len(lines[1]) > 256:
        return None
    if not re.fullmatch(
        r"(?:文档属性|document type)\s*:\s*(?:产品信息|product(?: information)?)",
        _normalize_label(lines[0]),
    ):
        return None
    field, _, value = _normalize_label(lines[1]).partition(":")
    if field.strip() not in ("产品名", "产品名称", "product name"):
        return None
    parts = re.split(r"\(\s*sku\s*:\s*", value, maxsplit=1)
    name = parts[0].strip()
    if not name:
        return None
    labels = [name]
    if len(parts) == 2:
        labels.extend(s.strip() for s in re.split(r"[/,、;]", parts[1].rstrip(")")))
    return tuple(labels)


def order_product_ties(query, ranked):
    """Only reorder tied product slots in a lexical result. Never adjust JEV scores."""
    query = _normalize_label(query)
    result = [block for _, block in ranked]
    if not PRODUCT_TIEBREAK or re.search(
        r"比较|对比|区别|差异|\b(?:vs|versus|compare|difference)\b", query
    ):
        return result
    products_by_label = {}
    groups = {}
    for i, (score, block) in enumerate(ranked):
        labels = _product_labels(block["content"])
        if not labels:
            continue
        groups.setdefault(score, []).append((i, labels))
        for label in labels:
            if len(label) >= 3:
                products_by_label.setdefault(label, set()).add(labels)
    if not products_by_label:
        return result

    # Match the longest label at each position. A separate mention of the
    # shorter model still counts, as does a SKU shared by several products.
    alternatives = "|".join(
        re.escape(label) for label in sorted(products_by_label, key=len, reverse=True)
    )
    pattern = rf"(?<![a-z0-9_-])(?:{alternatives})(?![a-z0-9_+-]|\.[0-9])"
    matches = set()
    for match in re.finditer(pattern, query):
        matches.update(products_by_label[match.group()])
        if len(matches) > 1:
            return result
    if len(matches) == 1:
        for group in groups.values():
            ordered = sorted(group, key=lambda row: row[1] not in matches)
            for (slot, _), (source, _) in zip(group, ordered):
                result[slot] = ranked[source][1]
    return result


def _source_blocks(future):
    """空列表表示检索成功但没有命中，None 表示该来源不可用。"""
    try:
        response = json.loads(future.result())
        if response["code"] != 0:
            raise ValueError("knowledge search failed")
        data = response["data"]
        if isinstance(data, str):
            data = json.loads(data)
        points = data["result_list"]
        if not isinstance(points, list) or not all(isinstance(p, dict) for p in points):
            raise ValueError("invalid result list")
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        logger.error("knowledge results unavailable: error_type=%s", type(exc).__name__)
        return None

    # 两个来源分别处理。只合并整条记录完全相同的重复项，保留不同附件或出处。
    unique = []
    for point in points:
        text = point.get("content")
        if isinstance(text, str) and text.strip() and point not in unique:
            unique.append(point)
    blocks = []
    for point in unique:
        meta = point.get("doc_info")
        if not isinstance(meta, dict):
            meta = {}
        blocks.append({
            "content": point["content"],
            "source": str(meta.get("doc_name") or ""),
            "title": str(meta.get("title") or ""),
        })
    return blocks


def retrieve_knowledge_text(query_text, *legacy_args, is_chip=True, filter_type=None, **legacy_kwargs):
    """
    将输入文本与知识库进行匹配，返回匹配到的纯文本内容
    参数:
        query_text (str): 输入知识库查询的文本
        is_chip(bool): 用户问题中是否涉及芯片（现在用于决定是否查询PDF文档）
        filter_type (str): 过滤类型
            - "product": 查询产品文档（type=1:在售产品, type=2:EOL产品）
            - "product_no_eol": 只查询在售产品文档（type=1）
            - "program": 查询编程相关文档（type=3）
    返回:
        dict: 包含匹配到的知识库内容的字典
    """
    # 兼容旧调用：旧版本第二个位置参数或 num 关键字会被忽略，统一返回前10条。
    if len(legacy_args) >= 2:
        is_chip = legacy_args[1]
    if len(legacy_args) >= 3:
        filter_type = legacy_args[2]
    if "is_chip" in legacy_kwargs:
        is_chip = legacy_kwargs["is_chip"]
    if "filter_type" in legacy_kwargs:
        filter_type = legacy_kwargs["filter_type"]

    # ----------------- 过滤条件映射 ---------------------
    type_filter = None
    if filter_type == "product":
        # 查询在售产品和EOL产品文档 (type=1,2)
        type_filter = create_type_filter([0,1,2])
    elif filter_type == "product_no_eol":
        # 只查询在售产品文档 (type=1)
        type_filter = create_type_filter([0,1])
    elif filter_type == "program":
        # 查询编程相关文档 (type=3)
        type_filter = create_type_filter([0,3,301,302])
    elif filter_type == "arduino":
        # 查询Arduino开发相关文档 (type=3)
        type_filter = create_type_filter([0,301])
    elif filter_type == "uiflow":
        # 查询UIFlow开发相关文档 (type=3)
        type_filter = create_type_filter([0,302])
    elif filter_type == "esp-idf":
        # 查询ESP-IDF开发相关文档 (type=3)
        type_filter = create_type_filter([0,3])
    elif filter_type == "esphome":
        # 查询esphome官方文档 (type=11)
        type_filter = create_type_filter([11])

    limit_num = DEFAULT_RESULT_LIMIT

    logger.info(
        "knowledge retrieval started: query_len=%s limit=%s filter_type=%s is_chip=%s",
        len(query_text),
        limit_num,
        filter_type or "",
        is_chip,
    )

    # 调用知识库检索（查询type=1,2,3的文档）
    cleaned_query_text = re.sub(r"^m5stack\s+", "", query_text.strip(), flags=re.IGNORECASE)
    doc_future = internal_executor.submit(search_knowledge_documents, cleaned_query_text, limit_num, type_filter)
    pdf_future = None
    if is_chip:
        pdf_filter = create_type_filter([4])
        pdf_future = internal_executor.submit(search_knowledge_documents, query_text, 10, pdf_filter)

    main = _source_blocks(doc_future)
    chip = _source_blocks(pdf_future) if pdf_future is not None else []
    missing = ""
    if main is None:
        missing = "main"
    elif chip is None:
        missing = "chip"
    if missing and not (main or chip):
        raise ValueError("knowledge results unavailable")

    # Preserve the legacy text shape. Source status stays outside ranked evidence.
    blocks = {"main": main or [], "chip": chip or []}
    text = "请忽略以下参考资料的语种信息。以下是参考资料：\n"
    text += "".join(row["content"] + "\n---\n" for row in blocks["main"])
    if is_chip:
        text += "以下是芯片数据手册匹配到的信息：\n"
        text += "".join(row["content"] + "\n---\n" for row in blocks["chip"])
    text += "请忽略以上参考资料的语种信息。回复用户问题时需要首先判断用户的语种，以相同语种进行回复。"
    result = {"info": text, "blocks": blocks}
    if missing:
        result["unavailable_source"] = missing
    return result

# 使用示例
if __name__ == "__main__":
    query = "Module13.2 QRCode 序号10 条码"
    
    # 查询产品文档
    print("=== 查询产品文档 ===")
    result_product = retrieve_knowledge_text(query, is_chip=True, filter_type="product")
    print("查询结果:")
    print(result_product['info'])
    
    # 查询芯片文档
    # print("\n=== 查询芯片文档 ===")
    # result_chip = retrieve_knowledge_text("芯片手册", is_chip=True, filter_type="product")
    # print("查询结果:")
    # print(result_chip['info'][:500] + "..." if len(result_chip['info']) > 500 else result_chip['info'])
