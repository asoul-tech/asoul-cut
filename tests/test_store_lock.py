"""candidates.json 跨进程加锁：跟直播的 follow 子进程每问完一个窗口整份写回，审核页面同时在改（直播中手动切、改起止）；
原来只有线程锁，两边会互相冲掉，Windows 上别的进程正开着读时 os.replace 换文件还会「拒绝访问」。"""

import subprocess
import sys
import textwrap
import time

import pytest
from test_cut import _cfg, _rec

from asoul_cut import store
from asoul_cut.config import ROOT

HOLD = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, sys.argv[1])
    from pathlib import Path
    from asoul_cut import store
    from asoul_cut.session import Recording
    rec = Recording(src=Path(sys.argv[2]), work=Path(sys.argv[3]), cfg={})
    with store.locked(rec):
        print("locked", flush=True)
        time.sleep(float(sys.argv[4]))
""")


def _hold(rec, sec):
    """另一个进程（像跟直播的 follow 子进程）拿着这一场 candidates.json 的锁 sec 秒。"""
    p = subprocess.Popen([sys.executable, "-c", HOLD, str(ROOT / "src"), str(rec.src), str(rec.work), str(sec)],
                         stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "locked"
    return p


def test_store_lock_across_processes(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, cands=[{"id": "c01", "start": 1.0, "end": 9.0, "title": "一", "status": "pending"}])
    # 嵌套拿锁（update 里调 load / save、调用方自己先拿着）不会自己卡住自己
    with store.locked(rec):
        with store.locked(rec):
            store.update(rec, "c01", lambda c: c.update(title="二"))
    assert store.get(rec, "c01")["title"] == "二"
    # 别的进程拿着：等它放开再读-改-写
    p = _hold(rec, 0.8)
    t = time.time()
    store.update(rec, "c01", lambda c: c.update(title="三"))
    waited = time.time() - t
    p.wait(10)
    assert waited >= 0.5 and store.get(rec, "c01")["title"] == "三"
    # 别的进程一直不放：最多等 LOCK_WAIT_SEC 秒就照样做（不能为这个卡住流水线）
    monkeypatch.setattr(store, "LOCK_WAIT_SEC", 0.3)
    p = _hold(rec, 5)
    try:
        t = time.time()
        store.update(rec, "c01", lambda c: c.update(title="四"))
        assert time.time() - t < 2 and store.get(rec, "c01")["title"] == "四"
    finally:
        p.kill()
        p.wait(10)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 上别的进程开着读时 os.replace 会失败，要靠锁排开")
def test_store_lock_serializes_reader_and_writer(tmp_path):
    """审核页面在读、跟直播的子进程同时整份写回：都拿着锁，写的一方不会碰上「文件被占用」。"""
    cfg = _cfg(tmp_path)
    rec = _rec(tmp_path, cfg, cands=[{"id": f"c{i:02d}", "start": float(i), "end": i + 5.0, "status": "pending"} for i in range(1, 300)])
    code = textwrap.dedent("""
        import sys
        sys.path.insert(0, sys.argv[1])
        from pathlib import Path
        from asoul_cut import store
        from asoul_cut.session import Recording
        rec = Recording(src=Path(sys.argv[2]), work=Path(sys.argv[3]), cfg={})
        for i in range(150):
            doc = store.load(rec)
            doc["n"] = i
            store.save(rec, doc)
    """)
    p = subprocess.Popen([sys.executable, "-c", code, str(ROOT / "src"), str(rec.src), str(rec.work)], stderr=subprocess.PIPE, text=True)
    while p.poll() is None:
        store.load(rec)
    assert p.returncode == 0, p.stderr.read()
    assert store.load(rec)["n"] == 149
