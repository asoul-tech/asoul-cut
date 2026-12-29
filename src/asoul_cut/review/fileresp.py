"""审核界面发文件用的 FileResponse：浏览器断开了就不再往下读文件。

Starlette 的 FileResponse 一块一块（64 KB）读文件、调 send，从不看连接还在不在；uvicorn 在连接断了以后 send 直接返回、不报错，
所以浏览器已经断开的请求照样把文件读到 Range 的结尾。mpegts.js 播录播原片时，每次跳转、每次缓冲够了暂停加载都会断开旧请求、
从新位置再开一个（`Range: bytes=N-`，一直到文件结尾）：7 小时 37 GB 的录播每断一次就在机械盘上空读几十 GB，几个一起读、
硬盘来回寻道一直响，播放器真正要的数据排不上，画面黑着，等空读的都读到文件尾才自己好
。

这里另起一个任务等 `http.disconnect`（和 Starlette 的 StreamingResponse 一个办法），等到了下一次 send 就抛出：
读文件的循环正常退出、文件正常关上，断开以后最多再多读一块。
"""

from __future__ import annotations

import anyio
from starlette.responses import FileResponse as _FileResponse
from starlette.types import Message, Receive, Scope, Send


class _Gone(Exception):
    """浏览器断开了，不用再发。"""


class FileResponse(_FileResponse):
    """和 Starlette 的 FileResponse 一样用（Range、HEAD、ETag 都照旧），只是浏览器断开了就停下、不再读文件。"""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await super().__call__(scope, receive, send)
            return
        gone = anyio.Event()

        async def watch() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass
            gone.set()

        async def send_alive(message: Message) -> None:
            if gone.is_set():
                raise _Gone
            await send(message)

        bg, self.background = self.background, None  # 后台任务别算在发送里：断开时不该跟着取消
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(watch)
                try:
                    await super().__call__(scope, receive, send_alive)
                except _Gone:
                    pass
                finally:
                    tg.cancel_scope.cancel()
        finally:
            self.background = bg
        if bg is not None:
            await bg()
