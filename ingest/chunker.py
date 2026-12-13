"""Parent-child 分块器。

策略：blocks → 贪心打包为父块（≤1024 token）→ 父块内打包子块（≤450 token）；
单块超长时按 token 硬切并带 ~13% 重叠。跨页/跨语义块不合并。
产出子块：[{"text", "page", "parent_id", "parent_text"}]
"""
import os
import uuid

os.environ.setdefault("HF_HUB_OFFLINE", "1")

try:
    from transformers import AutoTokenizer
except ImportError:  # 桌面版（FingertipR）不装 transformers，token 计数走 set_token_counter 注入
    AutoTokenizer = None

from config.settings import CHILD_OVERLAP, CHILD_TOKENS, PARENT_TOKENS, WEMM_MODEL_PATH

_tok = None
_token_counter = None  # 桌面版注入的字符估算（免 transformers/torch 依赖）


def set_token_counter(fn):
    """注入 token 计数替代实现（桌面版：CJK 1 字≈1 token，其余 4 字符≈1 token）。"""
    global _token_counter
    _token_counter = fn


def tokenizer():
    global _tok
    if AutoTokenizer is None:
        raise RuntimeError("transformers 不可用且未注入 token 计数器（桌面版请先 set_token_counter）")
    if _tok is None:
        _tok = AutoTokenizer.from_pretrained(str(WEMM_MODEL_PATH))
    return _tok


def n_tokens(text: str) -> int:
    if _token_counter is not None:
        return _token_counter(text)
    return len(tokenizer()(text, add_special_tokens=False)["input_ids"])


def _hard_split(text: str, limit: int, overlap: int) -> list[str]:
    """单块超限时按 token 硬切，带重叠。"""
    step = limit - overlap
    if _token_counter is not None:  # 字符估算模式（桌面版）：按字符硬切，CJK 语料近似等价
        return [text[i : i + limit] for i in range(0, len(text), step)]
    ids = tokenizer()(text, add_special_tokens=False)["input_ids"]
    return [
        tokenizer().decode(ids[i : i + limit])
        for i in range(0, len(ids), step)
    ]


def _split_block(block: dict, limit: int) -> list[dict]:
    if n_tokens(block["text"]) <= limit:
        return [block]
    return [{"text": t, "page": block["page"]} for t in _hard_split(block["text"], limit, CHILD_OVERLAP)]


def _pack(blocks: list[dict], limit: int) -> list[list[dict]]:
    """贪心打包：相邻同页块尽量合并，总长不超 limit。"""
    groups, cur, cur_tokens = [], [], 0
    for b in blocks:
        t = n_tokens(b["text"])
        same_page = not cur or cur[-1]["page"] == b["page"]
        if cur and (cur_tokens + t > limit or not same_page):
            groups.append(cur)
            cur, cur_tokens = [], 0
        cur.append(b)
        cur_tokens += t
    if cur:
        groups.append(cur)
    return groups


MIN_CHILD_CHARS = 8  # 子块最小长度：更短的是无实义碎片（"算力的"），短文本向量靠近质心会虚高相似度


def chunk(blocks: list[dict], file_hash: str) -> list[dict]:
    # 先保证每个 block ≤ 子块上限，再两级打包
    small = [s for b in blocks for s in _split_block(b, CHILD_TOKENS)]
    children = []
    for p_idx, parent_blocks in enumerate(_pack(small, PARENT_TOKENS)):
        parent_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{file_hash}:p{p_idx}"))
        parent_text = "\n\n".join(b["text"] for b in parent_blocks)
        page = next((b["page"] for b in parent_blocks if b["page"] is not None), None)
        for c_idx, group in enumerate(_pack(parent_blocks, CHILD_TOKENS)):
            text = "\n\n".join(b["text"] for b in group)
            if len(text.strip()) < MIN_CHILD_CHARS:
                continue  # 碎片防线
            children.append({
                "chunk_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{file_hash}:p{p_idx}:c{c_idx}")),
                "text": text,
                "page": group[0]["page"],
                "parent_id": parent_id,
                "parent_text": parent_text,
                "parent_page": page,
            })
    return children
