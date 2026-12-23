"""流式响应收尾的保护（issue #481）。

客户端在流式响应中途断开时，Starlette 的 StreamingResponse 会取消整个响应
任务（ASGI spec < 2.4 的 `listen_for_disconnect`）。anyio 取消作用域在任务退出
前会在**每个 await 点重新投递** CancelledError：生成器 finally 里第一句
`await resp.aclose()` 就会再次抛出，后面的 `_record()` 与抓包永远走不到。
结果是面板请求日志里**一条记录都没有**，上游却留下 Go 的 `context canceled`
—— 用户完全看不出是谁先断的。

shield 让清理与记账跑完，CancelledError 本身仍照常向上传播。放在独立模块是
因为网关路由、平台 SSE 层与 `services.wbforward` 的流式收尾都要用同一份实现，
而 `platforms` 包会反向依赖服务层，不能作为这里的依赖方向。
"""
from __future__ import annotations

import anyio

#: 客户端在流式响应中途断开时写进 `request_logs.error` 的原因（各流式协议共用）。
CLIENT_DISCONNECTED = 'client disconnected'


def shielded_cleanup() -> anyio.CancelScope:
    """返回一个屏蔽取消的作用域，保证流式收尾（关上游 + 记账）一定跑完。"""
    return anyio.CancelScope(shield=True)
