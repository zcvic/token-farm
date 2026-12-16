"""Discovery 模型目录。

在线权威来源是 `GET /v1/models`（这把 Key 真能调什么）；免登录的
`public/models` 用同一个 id 补上下文长度 / 输入类型 / 展示名（`merge_meta`
不增删条目）。两路都拿不到时退回 `constants.DEFAULT_MODELS`（2026-12-16 的
公开目录快照）。任何一级失败都不抛。
"""
from __future__ import annotations

from . import constants as C


def normalize(models: object) -> list[dict]:
    """把任意来源的模型条目归一成内部结构（坏条目丢掉）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for raw in models if isinstance(models, list) else []:
        if not isinstance(raw, dict):
            continue
        model_id = str(raw.get('id') or raw.get('model') or '').strip()
        if not model_id or model_id.lower() in seen:
            continue
        seen.add(model_id.lower())
        modalities = raw.get('modalities')
        if not isinstance(modalities, list) or not modalities:
            modalities = ['text']
        out.append({
            'id': model_id,
            'name': str(raw.get('name') or model_id),
            'context_length': int(raw.get('context_length') or 0),
            'max_tokens': int(raw.get('max_tokens') or 0),
            'modalities': [str(x) for x in modalities],
            'reasoning': bool(raw.get('reasoning')),
            'type': 'chat',
        })
    return out


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.DEFAULT_MODELS])


def merge_meta(primary: list[dict], extra: list[dict]) -> list[dict]:
    """用公开目录（`extra`）补 `/v1/models`（`primary`）缺失的元信息。

    `/v1/models` 才是「这把 Key 真的能调什么」的权威名单，所以**不增加、
    不删除**条目，只在同一个 id 上补上下文长度、输入类型与思考位；名字用
    公开目录的展示名（`DeepSeek-V4.1-Flash-1017`）比裸 id 好认。

    `extra` 里没有的 id 保持原样；`primary` 为空时直接返回空表，让调用方
    走「公开目录 / 内置快照」的降级链，而不是凭空把在售模型当成可用模型。
    """
    if not primary:
        return []
    by_id = {str(m.get('id') or '').strip().lower(): m
             for m in extra if m.get('id')}
    out: list[dict] = []
    for item in primary:
        model = dict(item)
        key = str(model.get('id') or '').strip().lower()
        meta = by_id.get(key)
        if meta:
            if meta.get('name'):
                model['name'] = meta['name']
            if not model.get('context_length') and meta.get('context_length'):
                model['context_length'] = meta['context_length']
            if meta.get('modalities'):
                model['modalities'] = list(meta['modalities'])
            if meta.get('reasoning'):
                model['reasoning'] = True
        out.append(model)
    return out
