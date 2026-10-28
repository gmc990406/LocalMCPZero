"""历史库单写线程（zero_histq）。

所有对 history.db 的写入都排队交给同一个后台线程、同一个 SQLite 连接串行执行：
  * WAL 模式 + 较长 busy_timeout（默认 30 秒），写事务一律 BEGIN IMMEDIATE；
  * 遇到 database is locked / busy 再按退避重试若干次；
  * 仍然失败时，把这条记录（已脱敏）追加到回补文件 <history.db>.pending.jsonl，不静默丢弃；
  * 写线程空闲时、以及下次启动时回放回补文件，回放成功的行从文件中移除。
本模块不依赖 server.py，便于单独测试。"""
import contextvars
import json
import os
import queue
import sqlite3
import threading
import time
from concurrent.futures import Future


def _is_lock_error(e: BaseException) -> bool:
    s = str(e).lower()
    return isinstance(e, sqlite3.OperationalError) and ("locked" in s or "busy" in s)


class HistWriter:
    def __init__(self, db_path: str, log=print, busy_ms: int = 30000, attempts: int = 4,
                 backoff: float = 0.25, idle_replay: float = 5.0, pragmas=("PRAGMA foreign_keys=ON",)):
        self.db = db_path
        self.spool = db_path + ".pending.jsonl"
        self.log = log
        self.busy_ms, self.attempts, self.backoff, self.idle_replay = busy_ms, attempts, backoff, idle_replay
        self.pragmas = pragmas
        self.q: "queue.Queue" = queue.Queue()
        self.conn = None
        self.replayer = None            # fn(c, rec) -> None：把一条回补记录写入库（由调用方提供）
        self.spooled = self.replayed = self.written = 0
        self._spool_lock = threading.Lock()
        self.th = threading.Thread(target=self._loop, name="zero-history-writer", daemon=True)
        self.th.start()

    # ---------- 连接 ----------
    def _connect(self):
        if self.conn is None:
            c = sqlite3.connect(self.db, timeout=self.busy_ms / 1000, isolation_level=None, check_same_thread=False)
            c.execute(f"PRAGMA busy_timeout={int(self.busy_ms)}")
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            for p in self.pragmas:
                c.execute(p)
            self.conn = c
        return self.conn

    def _drop_conn(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def _txn(self, fn):
        """在同一连接上执行一个写事务；锁冲突按退避重试，最终失败抛出"""
        last = None
        for attempt in range(self.attempts):
            try:
                c = self._connect()
                c.execute("BEGIN IMMEDIATE")
                try:
                    r = fn(c)
                    c.execute("COMMIT")
                    self.written += 1
                    return r
                except BaseException:
                    if c.in_transaction:
                        try:
                            c.execute("ROLLBACK")
                        except Exception:
                            self._drop_conn()
                    raise
            except sqlite3.OperationalError as e:
                last = e
                if not _is_lock_error(e):
                    raise
                if attempt + 1 < self.attempts:
                    time.sleep(self.backoff * (2 ** attempt))
        raise last

    # ---------- 对外接口 ----------
    def submit(self, fn, spool_rec: dict = None) -> Future:
        """排队执行 fn(conn)。fn 在提交方的 contextvars 上下文中运行（请求信息随之带入写线程）。
        spool_rec：最终写入失败时要落盘的记录（必须已脱敏）；为 None 表示失败只报错"""
        fut: Future = Future()
        if threading.current_thread() is self.th:      # 写线程内嵌套提交：直接执行，避免自等死锁
            try:
                fut.set_result(self._txn(fn))
            except Exception as e:
                fut.set_exception(e)
            return fut
        self.q.put((fn, contextvars.copy_context(), fut, spool_rec))
        return fut

    def call(self, fn, timeout: float = 60):
        return self.submit(fn).result(timeout)

    def flush(self, timeout: float = 30) -> bool:
        """等待此前排队的写入全部完成"""
        try:
            self.submit(lambda c: None).result(timeout)
            return True
        except Exception:
            return False

    def request_replay(self):
        """在写线程中回放回补文件（启动时调用）"""
        self.q.put("replay")

    def close(self, timeout: float = 15):
        self.q.put(None)
        self.th.join(timeout)

    # ---------- 回补文件 ----------
    def _spool_append(self, rec: dict):
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self._spool_lock:
            with open(self.spool, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
        self.spooled += 1

    def pending(self) -> int:
        try:
            with open(self.spool, encoding="utf-8") as f:
                return sum(1 for ln in f if ln.strip())
        except FileNotFoundError:
            return 0

    def replay(self) -> int:
        """回放回补文件（在写线程中调用，或写线程启动前）。成功的行移除，失败的行原样保留"""
        if not self.replayer or not os.path.exists(self.spool):
            return 0
        with self._spool_lock:
            try:
                with open(self.spool, encoding="utf-8") as f:
                    lines = [ln for ln in f.read().splitlines() if ln.strip()]
            except FileNotFoundError:
                return 0
            done, keep = 0, []
            for i, ln in enumerate(lines):
                try:
                    rec = json.loads(ln)
                except ValueError:
                    self.log(f"历史回补文件中有无法解析的一行，已保留到 .bad：{ln[:80]}")
                    with open(self.spool + ".bad", "a", encoding="utf-8") as b:
                        b.write(ln + "\n")
                    continue
                try:
                    self._txn(lambda c, r=rec: self.replayer(c, r))
                    done += 1
                except Exception as e:
                    self.log(f"历史回补暂未成功（{e}），剩余 {len(lines) - i} 条稍后再试")
                    keep = lines[i:]
                    break
            tmp = self.spool + ".tmp"
            if keep:
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write("\n".join(keep) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.spool)
            else:
                os.remove(self.spool)
        self.replayed += done
        if done:
            self.log(f"历史回补：已补写 {done} 条记录")
        return done

    # ---------- 写线程 ----------
    def _loop(self):
        while True:
            try:
                item = self.q.get(timeout=self.idle_replay)
            except queue.Empty:
                try:
                    self.replay()
                except Exception as e:
                    self.log(f"历史回补失败：{e}")
                continue
            if item is None:
                break
            if item == "replay":
                try:
                    self.replay()
                except Exception as e:
                    self.log(f"历史回补失败：{e}")
                continue
            fn, ctx, fut, rec = item
            try:
                fut.set_result(self._txn(lambda c: ctx.run(fn, c)))
            except Exception as e:
                if rec is not None:
                    try:
                        self._spool_append(rec)
                        self.log(f"写入历史失败：{e}；已落盘到回补文件，稍后自动补写")
                    except Exception as e2:
                        self.log(f"写入历史失败：{e}；回补文件也写入失败：{e2}")
                else:
                    self.log(f"写入历史失败：{e}")
                fut.set_exception(e)
        # 退出前尽量处理剩余排队（close 之后不再接收）
        while True:
            try:
                item = self.q.get_nowait()
            except queue.Empty:
                break
            if item and item != "replay":
                fn, ctx, fut, rec = item
                try:
                    fut.set_result(self._txn(lambda c: ctx.run(fn, c)))
                except Exception as e:
                    if rec is not None:
                        try:
                            self._spool_append(rec)
                        except Exception:
                            pass
                    fut.set_exception(e)
        self._drop_conn()
