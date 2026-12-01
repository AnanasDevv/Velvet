# -*- coding: utf-8 -*-
"""
게임 입장 — Play 버튼 자동 클릭 · 내 서버로 복귀 (로블록스 꺼짐 복구 · 모드가 다른 서버에 들어갈 때)
1. 로블록스 창이 뜰 때까지 기다림
2. 창을 맨 앞으로 → 지정한 Play 버튼 위치를 일정 간격으로 클릭
3. 로블록스 로그에 '"state":"Equipped' 가 새로 찍히면(= 게임에 들어감) 멈춤
"""
import threading
import time

import macro
import biome

INGAME_MARK = '"state":"Equipped'


class LogWatch:
    """Only checks log lines written after it started"""

    def __init__(self, log_dir=None, new_only=False):
        self.log_dir = log_dir
        self.new_only = new_only            # 서버 접속 시: 새로 실행된 로블록스의 로그만 인정 (이전 클라이언트 기록 무시)
        self.pos = {}
        self.hit_file = None
        p = biome.latest_log(log_dir)
        self.base = p
        if p:
            try:
                self.pos[p] = p.stat().st_size      # 기존 파일은 지금 크기부터
            except OSError:
                pass

    def in_game(self):
        p = biome.latest_log(self.log_dir)
        if not p:
            return False
        start = self.pos.get(p, 0)                  # 새로 생긴 파일은 처음부터
        try:
            # 끝까지 써진 줄만 읽음 — 반쯤 써진 줄을 읽고 넘어가면 그 줄의 입장 표시를 통째로 놓쳐서
            # Play 를 계속 누르다가 시간 초과로 복귀하던 문제
            text, self.pos[p] = biome.read_new(p, start)
        except OSError:
            return False
        if self.new_only and p == self.base:
            return False
        if INGAME_MARK in text:
            self.hit_file = p                       # 게임에 들어간 로그 파일 (모드가 바이옴 확인에 씀)
            return True
        return False


class PlayClicker:
    def __init__(self, get_cfg, log, log_dir=None, on_ingame=None, on_fail=None):
        self.get_cfg = get_cfg          # () -> play 설정 dict
        self.on_ingame = on_ingame      # (로그 파일, 이유) — 게임 입장 확인 후
        self.on_fail = on_fail          # (이유) — 입장 못 하고 끝남 (사용자가 멈춘 경우 제외)
        self.log = log                  # (msg, color)
        self.log_dir = log_dir
        self.stop_ev = threading.Event()
        self.thread = None
        self.lock = threading.Lock()
        self.state = {"running": False, "msg": "Idle", "clicks": 0}
        self.reason = ""                # 지금(마지막) 클릭 이유: 서버 접속 · 복귀 · 테스트
        self.gen = 0                    # 시작할 때마다 +1 — 그 사이 새로 시작했으면 옛 클릭의 실패 알림은 버림

    def running(self):
        return bool(self.thread and self.thread.is_alive())

    def snapshot(self):
        with self.lock:
            return dict(self.state, running=self.running())

    def _set(self, **kw):
        with self.lock:
            self.state.update(kw)

    def stop(self):
        self.stop_ev.set()

    def start(self, reason="", load_wait=None):
        """Stops and restarts if already running"""
        if self.running():
            self.stop()
            self.thread.join(3)
        self.stop_ev = threading.Event()
        self.reason = reason
        self.gen += 1
        watch = LogWatch(self.log_dir, new_only=reason != "Test")   # 실행 직전 로그 위치 기억
        self.thread = threading.Thread(target=self._run, args=(reason, load_wait, watch, self.stop_ev, self.gen),
                                       daemon=True)
        self.thread.start()
        return True

    def _sleep(self, sec, stop):
        return stop.wait(max(0.0, sec))

    def _run(self, reason, load_wait, watch, stop, gen=0):
        cfg = self.get_cfg() or {}
        pos, skip = cfg.get("pos"), cfg.get("skip_pos")
        if not pos or not skip:
            miss = " · ".join(n for n, v in (("Play button", pos), ("Click to skip button", skip)) if not v)
            self.log(f"Not clicking — the {miss} position is not picked (pick it in Recovery · Game entry)", "n")
            return
        targets = [("Play", pos), ("Click to skip", skip)]   # 번갈아 클릭
        interval = max(0.05, float(cfg.get("interval", 0.15)))
        max_time = max(10.0, float(cfg.get("max_time", 300)))
        wait0 = float(cfg.get("load_wait", 5) if load_wait is None else load_wait)
        self._set(clicks=0, msg="Waiting for the Roblox window")
        self.log(f"Play auto-click starting{' (' + reason + ')' if reason else ''}", "c")
        try:
            hwnd = macro.wait_for_roblox(90, stop)
            if not hwnd:
                if not stop.is_set():
                    self.log("The Roblox window did not open — Play clicking cancelled", "r")
                return
            # 링크로 클라이언트가 새로 뜬 경우: 바로 맨 앞으로 끌어옴
            macro.focus(hwnd, wait=0.1)
            fg = "Brought to the front" if macro.is_foreground(hwnd) else "Could not bring to the front"
            self.log(f"Roblox window detected ({fg}) — clicking Play / Click to skip in {wait0:g}s", "d")
            if wait0 > 0:
                self._set(msg=f"Waiting {wait0:g}s for loading")
                if self._sleep(wait0, stop):
                    return
            end = time.time() + max_time
            clicks = 0
            # 먼저 클릭하고 → 그 뒤에 로그 확인 (클릭 전에 찍힌 기록은 무시)
            watch.in_game()
            with macro.fast_timing():                # 클릭하는 동안만 타이머 1ms + 우선순위 높음
                t_next = time.time()                 # 클릭 시간표 (렉으로 밀려도 다음 클릭에서 따라잡음)
                while not stop.is_set() and time.time() < end:
                    hwnd = macro.roblox_window_cached()
                    rect = macro.client_rect(hwnd) if hwnd else None
                    if not rect or rect[2] < 50 or rect[3] < 50:
                        self._set(msg="No Roblox window")
                        if self._sleep(1, stop):
                            return
                        t_next = time.time()
                        continue
                    name, tp = targets[clicks % 2]
                    macro.focus(hwnd, wait=0.3 if clicks == 0 else 0)
                    if clicks == 0:
                        t_next = time.time()
                    x, y = macro.to_screen(tp[0], tp[1], rect)
                    macro.move_to(x + 3, y + 3)      # 로블록스 버튼이 마우스를 인식하도록 근처로 옮겼다가
                    time.sleep(0.03)
                    macro.click(x, y, hold_ms=30)
                    clicks += 1
                    if clicks <= 2:
                        fg = "In front" if macro.is_foreground(hwnd) else "Could not bring forward"
                        self.log(f"Clicking {name} — screen ({x}, {y}) · Roblox window {rect[2]}x{rect[3]} · {fg}", "d")
                    self._set(clicks=clicks, msg=f"Clicking {name} (try {clicks}) · checking entry")
                    # 다음 클릭 시각: 시간표 기준. 렉으로 한 간격 넘게 밀렸으면 몰아서 누르지 않고 지금부터 다시
                    t_next += interval
                    if time.time() - t_next > interval:
                        t_next = time.time()
                    first = True
                    while first or time.time() < t_next:
                        first = False
                        if watch.in_game():
                            self.log(f"Game entry confirmed — Play clicking ends ({clicks} clicks)", "g")
                            if self.on_ingame and reason != "Test":
                                threading.Thread(target=self.on_ingame, args=(watch.hit_file, reason),
                                                 daemon=True).start()
                            return
                        left = t_next - time.time()
                        if left > 0 and self._sleep(min(0.25, left), stop):
                            return
                        if stop.is_set():
                            return
            if not stop.is_set():
                self.log(f"Play clicking stopped — game entry was not confirmed within {int(max_time)}s", "y")
        except Exception as e:
            self.log(f"Play click error: {e}", "r")
        finally:
            if stop.is_set():
                self.log("Play clicking stopped", "d")
            self._set(msg="Idle")
            if not watch.hit_file and not stop.is_set() and self.on_fail and reason != "Test" and gen == self.gen:
                def fail():
                    if gen == self.gen:             # 그 사이 새 접속이 시작됐으면 무시
                        self.on_fail(reason)
                threading.Thread(target=fail, daemon=True).start()


class Returner:
    """Macro return: close all Roblox clients → 1s → join the own-server link → click Play"""

    def __init__(self, get_cfg, log, play, kill, launch, before_launch=None):
        self.get_cfg = get_cfg          # () -> ret 설정 dict
        self.log = log
        self.play = play                # PlayClicker
        self.kill = kill                # () -> 로블록스 전부 종료
        self.launch = launch            # (링크) -> 실행
        self.before_launch = before_launch   # () — 내 서버 링크를 열기 직전 (바이옴 웹후크 다시 켜기)
        self.stop_ev = threading.Event()
        self.thread = None
        self.lock = threading.Lock()
        self.state = {"running": False, "msg": "Idle"}

    def running(self):
        return bool(self.thread and self.thread.is_alive())

    def snapshot(self):
        with self.lock:
            return dict(self.state, running=self.running())

    def _set(self, **kw):
        with self.lock:
            self.state.update(kw)

    def stop(self):
        self.stop_ev.set()

    def start(self, reason=""):
        if self.running():
            return False
        self.stop_ev = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(reason, self.stop_ev), daemon=True)
        self.thread.start()
        return True

    def _run(self, reason, stop):
        link = ((self.get_cfg() or {}).get("ps_link") or "").strip()
        if not link:
            self.log("Not returning — no PS link to return to (enter it in the return settings)", "n")
            return
        try:
            self.log(f"Macro return starting{' (' + reason + ')' if reason else ''} — closing Roblox", "c")
            self._set(msg="Closing Roblox")
            self.kill()
            self._set(msg="Wait 1s")
            if stop.wait(1.0):
                self.log("Macro return stopped", "d")
                return
            self._set(msg="Joining the own server")
            if self.before_launch:
                self.before_launch()
            self.launch(link)
            self.play.start("Return")
        except Exception as e:
            self.log(f"Macro return error: {e}", "r")
        finally:
            self._set(msg="Idle")
