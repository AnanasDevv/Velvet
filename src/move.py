# -*- coding: utf-8 -*-
"""
이동 — 기준 장소에서 사용자가 직접 걸어간 키 입력을 그대로 다시 눌러 원하는 장소로 감 (TinyTask 처럼 · Click to Move 는 안 씀)
외부 앱이라 게임 안 좌표를 모르므로, 매번 'Same spot · same screen'을 만든 뒤 같은 키를 같은 시간에 누름:
  1. 기준 장소: 리셋(Esc → R → Enter) → / · 채팅 · 도감 열고 닫기 · / · Enter (카메라 정렬)
     → W 1초 → W+A 7초 → A 1초 (0.75초 뒤부터 W 0.25초 같이) (구석으로 걸어가 항상 같은 자리) → 우클릭 드래그(위에서 내려다보기) → O 2.5초 (최대 줌)
  2. 길 기록: 기준 장소에 도착하면 사용자가 W · A · S · D · Space (+ 로블록스 창 안 왼쪽 클릭) 로 걸어감
     → 처음 키를 누른 순간부터 도착(F6 또는 화면의 [도착])까지 누르고 뗀 시각을 저장
  3. 이동: 기준 장소 → 저장한 입력을 같은 시각에 그대로 누르고 뗌
"""
import threading
import time

import macro

ARRIVE_KEY = "f6"        # 시간 잴 때 도착하면 누르는 키
MEASURE_MAX = 180.0      # 시간 재기 최대 (초)
MOVE_KEYS = ("w", "a", "s", "d", "o", "space", "shift", "e")
REC_KEYS = ("w", "a", "s", "d", "space")   # 길 기록에 쓰는 키 (그 밖의 키는 기록 안 함 · E 는 안 씀)
REC_MAX = 300.0          # 길 기록 최대 (초)


class Stopped(Exception):
    pass


class Mover:
    LABEL = "Moving"

    def __init__(self, get_base, get_move, log, set_route=None, before=None, after=None, banner=None, progress=None):
        self.get_base = get_base            # 통합 위치 (Collection 버튼 · 닫기 위치)
        self.get_move = get_move            # 이동 설정 (move)
        self.log = log
        self.set_route = set_route          # (장소, 길) → 기록한 길 저장
        self.before, self.after = before, after   # 자동 낚시 잠깐 멈춤 / 이어감
        self.banner = banner                # 화면 위 안내 띠: banner('move' · 'record' · None)
        self.progress = progress            # 안내 띠 게이지: progress(목표 0~1, 걸리는 초)
        self._plan, self._acc = 0.0, 0.0    # 이번 이동 전체 예상 시간 · 지금까지 지난 예상 시간
        self.stop_ev = threading.Event()
        self.arrive_ev = threading.Event()
        self.thread = None
        self.lock = threading.Lock()
        self.state = {"msg": "Idle", "measuring": None, "error": None}

    # ---- 상태
    def running(self):
        """Moving is running (this thread · or borrowed elsewhere like selling)"""
        return bool(self.thread and self.thread.is_alive()) or bool(self.state.get("ext"))

    def snapshot(self):
        with self.lock:
            return dict(self.state, running=self.running())

    def _set(self, **kw):
        with self.lock:
            self.state.update(kw)

    def stop(self):
        self.stop_ev.set()

    def arrive(self):
        """Timing: arrive (the on-screen [Arrive] button)"""
        self.arrive_ev.set()

    # ---- 실행 (별도 스레드)
    def start(self, job, *args):
        """job: 'base' (to the base spot) / 'rev' (opposite base spot) / 'place' (to place i) / 'record' (record place i's route)"""
        if self.running():
            return False
        self.stop_ev = threading.Event()
        self.arrive_ev.clear()
        self._set(error=None)
        self.thread = threading.Thread(target=self._run, args=(job, args), daemon=True)
        self.thread.start()
        return True

    def _run(self, job, args):
        held = False
        try:
            if self.before:
                held = True
                if self.before() is False:
                    self.log("Move cancelled — auto fishing did not stop", "y")
                    return
            if job == "base":
                self.plan(self.base_time())
            elif job == "rev":
                self.plan(self.rev_time())
            elif job == "place":
                self.plan(self.start_time(args[0]) + self.place_time(args[0]))
            elif job == "record":
                self.plan(self.start_time(args[0]))
            else:
                self.plan(0)
            self._banner("move")
            if job == "base":
                self.go_base()
                self.log("Arrived at the base spot", "g")
            elif job == "rev":
                self.go_base_rev()
                self.log("Arrived at the opposite base spot", "g")
            elif job == "place":
                self.go_place(*args)
            elif job == "record":
                self.record(*args)
        except Stopped:
            self.log("Moving stopped", "y")
        except Exception as e:
            self._set(error=str(e))
            self.log(f"Move error: {e}", "n")
        finally:
            self._release_keys()
            self._banner(None)
            self._set(msg="Idle", measuring=None)
            if held and self.after:
                self.after()

    # ---- 게이지 (안내 띠가 예상 시간에 맞춰 차오름)
    def base_time(self):
        """Estimated time to the base spot (the go_base order · same math as the on-screen total)"""
        m = self.get_move() or {}
        return 4.9 + float(m.get("reset_wait", 3.5)) + float(m.get("w_time", 1.0)) + float(m.get("wa_time", 7.0)) \
            + max(float(m.get("a_time", 1.0)), float(m.get("w2_time", 0.25))) + float(m.get("sd_time", 0.25)) \
            + max(float(m.get("o_time", 2.5)), float(m.get("tilt_px", 800)) / 20 * 0.015)

    def rev_time(self):
        """Estimated time to the opposite base spot (the go_base_rev order)"""
        m = self.get_move() or {}
        return 4.4 + float(m.get("reset_wait", 3.5)) + max(float(m.get("o_time", 2.5)), float(m.get("tilt_px", 800)) / 20 * 0.015) \
            + float(m.get("rsd_time", 1.0)) + max(float(m.get("rs_time", 6.0)), float(m.get("ra_time", 1.0)))

    def quest_time(self):
        """Quest board steps (E → wait → Exit → D) + a final D"""
        m = self.get_move() or {}
        return 0.6 + float(m.get("q_wait", 1.5)) + float(m.get("qd_time", 2.0)) + float(m.get("qd_wait", 0.65)) + float(m.get("rd_time", 2.0))

    def is_rev(self, i):
        """Places that start from the opposite base spot (potion crafting — the exact opposite direction of fishing)"""
        try:
            return self._place(i).get("feat") == "mcraft"
        except RuntimeError:
            return False

    def start_time(self, i):
        return self.rev_time() if self.is_rev(i) else self.base_time()

    def place_time(self, i):
        """The recorded route length + arrival margin"""
        m = self.get_move() or {}
        try:
            r = self._place(i).get("route") or {}
        except RuntimeError:
            return 0.0
        return float(r.get("len") or 0) + float(m.get("margin", 0.3)) if r.get("ev") else 0.0

    def plan(self, total):
        """The whole move's estimated time (0 = no gauge)"""
        self._plan, self._acc = float(total), 0.0

    def _advance(self, sec, cap=1.0):
        """Fills the gauge by that much over the next sec seconds"""
        if self._plan <= 0 or not self.progress:
            return
        self._acc += sec
        try:
            self.progress(min(cap, self._acc / self._plan), sec)
        except Exception:
            pass

    # ---- 도우미
    def _banner(self, kind):
        if self.banner:
            try:
                self.banner(kind)
            except Exception:
                pass

    def _check(self):
        if self.stop_ev.is_set() or macro.key_down_now("f7"):
            self.stop_ev.set()
            raise Stopped()

    def _wait(self, sec):
        end = time.time() + max(0.0, float(sec))
        while True:
            self._check()
            left = end - time.time()
            if left <= 0:
                return
            time.sleep(min(0.03, left))

    def _rect(self):
        hwnd = macro.roblox_window_cached(1.0)
        rect = macro.client_rect(hwnd) if hwnd else None
        if not rect or rect[2] < 50:
            raise RuntimeError("Could not find the Roblox window")
        # 이동은 키 입력이 들어가야 함 → 로블록스가 맨 앞이 아니면 앞으로 가져오고 제목 줄을 한 번 눌러 입력을 받게 함
        if macro.focus(hwnd, wait=0.15, click=True):
            self.log("Brought the Roblox window to the front", "d")
        if not macro.is_foreground(hwnd):
            raise RuntimeError("Could not bring the Roblox window to the front — click the Roblox window once")
        return rect

    def _click(self, pos, button="left"):
        if button == (self.get_move() or {}).get("button", "right"):
            macro.mark_moved()                   # 갈 곳 클릭 (Click to Move)
        rect = self._rect()
        x, y = macro.to_screen(pos[0], pos[1], rect)
        macro.click(x, y, button=button)

    @staticmethod
    def _release_keys():
        for k in MOVE_KEYS:
            try:
                macro.key_up(k)
            except Exception:
                pass
        try:
            macro.mouse_button("right", False)      # 화면 돌리던 우클릭이 눌린 채 남지 않게
        except Exception:
            pass

    # ---- 미리 확인 (시작하기 전에 알림으로 알려 주려고)
    BASE_KEYS = (("chat_pos", "Chat button"), ("collection_pos", "Index button"), ("collection_close", "Index Exit"))

    def base_missing(self):
        b = self.get_base() or {}
        miss = [n for k, n in self.BASE_KEYS if not b.get(k)]
        return f"Pick these first: {', '.join(miss)} (Macro settings → Shared positions → Movement · base spot)" if miss else None

    def path_missing(self, i):
        """Whether place i's route is recorded → message or None"""
        places = (self.get_move() or {}).get("places") or []
        if not 0 <= i < len(places):
            return "Place not found"
        pl = places[i]
        if not (pl.get("route") or {}).get("ev"):
            return f"The route to {pl['name'] or 'the place'} must be recorded first (Macro settings → Places → [Record route])"
        return None

    # ---- 1. 기준 장소 (사용자가 정한 순서)
    def _hold_with(self, key, sec, extra, extra_sec):
        """Holds key for sec seconds, also pressing extra from extra_sec before the end (key is never released midway)"""
        macro.mark_moved()
        sec, extra_sec = max(0.0, float(sec)), max(0.0, float(extra_sec))
        start = time.time()
        end, extra_at = start + max(sec, extra_sec), start + max(0.0, sec - extra_sec)
        keys = [key]
        try:
            macro.key_down(key)
            while time.time() < end:
                self._check()
                if extra not in keys and time.time() >= extra_at:
                    keys.append(extra)
                    macro.key_down(extra)
                time.sleep(min(0.033, max(0.0, min(end, extra_at if extra not in keys else end) - time.time())))
                if time.time() < end:
                    for k in keys:
                        macro.key_down(k)          # 자동 반복 (A 는 계속 눌린 채로)
        finally:
            for k in reversed(keys):
                macro.key_up(k)

    def _hold(self, keys, sec):
        """키들을 sec 초 동안 누르고 있다가 뗌 (멈추면 바로 뗌)
        진짜 키보드처럼 누르는 동안 'Pressed' 신호를 계속 다시 보냄 (약 30번/초) — 한 번만 보내면
        누를 때마다 한 칸씩 움직이는 것(O 키 줌 · 화면 기울이기 등)은 한 칸만 움직이고 끝났음"""
        if any(k in ("w", "a", "s", "d", "space") for k in keys) and sec > 0:
            macro.mark_moved()                   # 캐릭터가 움직임 → 다음 리셋은 해야 함
        try:
            for k in keys:
                macro.key_down(k)
            end = time.time() + max(0.0, float(sec))
            while time.time() < end:
                self._check()
                time.sleep(min(0.033, max(0.0, end - time.time())))
                if time.time() < end:
                    for k in keys:
                        macro.key_down(k)          # 자동 반복 (키보드를 꾹 누를 때와 같음)
        finally:
            for k in reversed(keys):
                macro.key_up(k)

    def _tilt_and_zoom(self, px, sec):
        """O 키(최대 줌)를 누르고 있는 동안 동시에 우클릭 드래그로 화면을 내려다보게 함
        O 는 sec 초 동안 (진짜 키보드처럼 자동 반복) · 드래그는 20px 씩 10ms 마다, 다 끌면 우클릭을 뗌"""
        rect = self._rect()
        macro.move_to(rect[0] + rect[2] // 2, rect[1] + rect[3] // 2)
        self._wait(0.1)
        dragging = px > 0
        try:
            macro.key_down("o")
            if dragging:
                macro.mouse_button("right", True)
            start = time.time()
            end = start + max(0.0, sec)
            next_key, done = start + 0.033, 0
            while True:
                self._check()
                now = time.time()
                if dragging:
                    if done < px:
                        step = min(20, px - done)
                        macro.move_rel(0, step)
                        done += step
                    else:
                        macro.mouse_button("right", False)
                        dragging = False
                if now >= end and not dragging:
                    break
                if now >= next_key and now < end:
                    macro.key_down("o")         # 자동 반복
                    next_key = now + 0.033
                time.sleep(0.01)
        finally:
            if dragging:
                macro.mouse_button("right", False)
            macro.key_up("o")

    def _tilt_down(self, px):
        """화면을 위에서 아래로 내려다보게: 화면 가운데에서 우클릭을 누른 채 마우스를 아래로 끌기 (로블록스 카메라 돌리기)
        한 번에 크게 옮기면 게임이 놓칠 수 있어서 20px 씩 나눠서 · 카메라는 끝까지 가면 멈추므로 넉넉히 끌어도 됨"""
        if px <= 0:
            return
        rect = self._rect()
        macro.move_to(rect[0] + rect[2] // 2, rect[1] + rect[3] // 2)
        self._wait(0.1)
        try:
            macro.mouse_button("right", True)
            self._wait(0.05)
            done = 0
            while done < px:
                self._check()
                step = min(20, px - done)
                macro.move_rel(0, step)
                done += step
                time.sleep(0.01)
            self._wait(0.05)
        finally:
            macro.mouse_button("right", False)

    def align_camera(self):
        """/ → 채팅 버튼 → 도감 버튼 → 도감 Exit → / → Enter (각 0.5초) — 도감을 열고 닫으면 카메라가 캐릭터 뒤로 맞춰짐
        (채팅창이 도감 Exit 를 가릴 때가 있어서 앞뒤로 채팅 버튼을 눌러 채팅창을 접었다 폄)"""
        b = self.get_base() or {}
        miss = [n for k, n in self.BASE_KEYS if not b.get(k)]
        if miss:
            raise RuntimeError(f"Shared positions needed: {', '.join(miss)}")
        self._rect()
        macro.key_tap("/")
        self._wait(0.5)
        self._click(b["chat_pos"])
        self._wait(0.5)
        self._click(b["collection_pos"])
        self._wait(0.5)
        self._click(b["collection_close"])
        self._wait(0.5)
        macro.key_tap("/")
        self._wait(0.5)
        macro.key_tap("enter")
        self._wait(0.3)

    def go_base(self):
        """Esc → R → Enter (리셋 · 0.5초 간격) → 3.5초 → / → 채팅 버튼 → 도감 버튼 → 도감 Exit → / → Enter (각 0.5초)
        → W 1초 → W+A 7초 → A 1초 (0.75초 뒤부터 W 0.25초 같이) → S+D 0.25초 → 0.5초 → O 2.5초 (최대 줌) 누르는 동안 동시에 우클릭 드래그로 위에서 내려다보기"""
        mv = self.get_move() or {}
        miss = self.base_missing()
        if miss:
            raise RuntimeError(miss)
        self._set(msg="To the base spot · reset")
        self._advance(self.base_time())
        self._reset(mv)
        self._set(msg="To the base spot · camera align (chat · index)")
        self.align_camera()
        self._set(msg="To the base spot · walking (W → W+A → A → W → S+D)")
        self._rect()
        self._hold(("w",), float(mv.get("w_time", 1.0)))
        self._hold(("w", "a"), float(mv.get("wa_time", 7.0)))
        # A 를 a_time 동안 누르고, A 를 누르기 시작한 지 (a_time - w2_time) 뒤부터 끝까지 W 도 같이 (기본: A 1초 · 0.75초 뒤 W 0.25초)
        self._hold_with("a", float(mv.get("a_time", 1.0)), "w", float(mv.get("w2_time", 0.25)))
        self._hold(("s", "d"), float(mv.get("sd_time", 0.25)))     # 그 다음 S + D 같이
        self._wait(0.5)
        self._set(msg="To the base spot · look down + max zoom (right-click drag + O)")
        self._tilt_and_zoom(int(mv.get("tilt_px", 800)), float(mv.get("o_time", 2.5)))
        self._wait(0.3)

    def _reset(self, mv):
        self._release_keys()
        self._rect()
        self._wait(0.2)
        if macro.reset_fresh():                  # 방금 리셋하고 안 움직였음 → 또 리셋하지 않음 (리셋 쿨타임)
            self.log("Just reset — skipping the reset", "d")
        else:
            for k in ("esc", "r", "enter"):
                macro.key_tap(k)
                self._wait(0.5)
            macro.mark_reset()
            self._wait(max(0.0, float(mv.get("reset_wait", 3.5)) - 0.5))

    def go_base_rev(self):
        """반대쪽 기준 장소 (포션 제작처럼 낚시와 정반대 방향으로 갈 때)
        리셋 → 카메라 정렬(채팅 · 도감) → 내려다보기 + 최대 줌 → S+D 1초 → S 6초 (5초 뒤부터 A 1초 같이)"""
        mv = self.get_move() or {}
        miss = self.base_missing()
        if miss:
            raise RuntimeError(miss)
        self._set(msg="To the opposite base spot · reset")
        self._advance(self.rev_time())
        self._reset(mv)
        self._set(msg="To the opposite base spot · camera align (chat · index)")
        self.align_camera()
        self._set(msg="To the opposite base spot · look down + max zoom (right-click drag + O)")
        self._tilt_and_zoom(int(mv.get("tilt_px", 800)), float(mv.get("o_time", 2.5)))
        self._wait(0.3)
        self._set(msg="To the opposite base spot · walking (S+D → S → S+A)")
        self._rect()
        self._hold(("s", "d"), float(mv.get("rsd_time", 1.0)))
        # S 를 rs_time 동안 누르고, 끝나기 ra_time 초 전부터 A 도 같이 (기본: S 6초 · 5초 뒤 A 1초)
        self._hold_with("s", float(mv.get("rs_time", 6.0)), "a", float(mv.get("ra_time", 1.0)))
        self._wait(0.5)

    def go_start(self, i):
        """Place i's start: the opposite base spot for potion crafting · the base spot for the rest"""
        if self.is_rev(i):
            self.go_base_rev()
        else:
            self.go_base()

    # ---- 2. 장소로
    def _place(self, i):
        places = (self.get_move() or {}).get("places") or []
        if not 0 <= i < len(places):
            raise RuntimeError("Place not found")
        return places[i]

    def _until(self, t):
        """Waits until the perf_counter time t (checks F7 · densely near the end)"""
        while True:
            self._check()
            left = t - time.perf_counter()
            if left <= 0:
                return
            time.sleep(min(0.01, left) if left > 0.002 else 0)

    def walk(self, i):
        """Replays place i's recorded route (assumes you stand at the base spot) — keys press and release together · clicks at the same spot"""
        pl, mv = self._place(i), self.get_move() or {}
        r = pl.get("route") or {}
        ev = r.get("ev") or []
        if not ev:
            raise RuntimeError(f"The route to {pl['name'] or 'the place'} must be recorded first (Macro settings → Places → [Record route])")
        name = pl["name"] or "Place"
        self._set(msg=f"Going to {name} (recorded route · {float(r.get('len') or 0):g}s)")
        self._advance(self.place_time(i))
        self._rect()
        macro.mark_moved()                         # 캐릭터가 움직임 → 다음 리셋은 해야 함
        down = set()
        t0 = time.perf_counter()
        try:
            for t, k, v in ev:
                self._until(t0 + float(t))
                if k == "click":
                    self._click(v, "left")
                elif v:
                    macro.key_down(k)
                    down.add(k)
                else:
                    macro.key_up(k)
                    down.discard(k)
            self._until(t0 + float(r.get("len") or 0))
        finally:
            for k in down:
                macro.key_up(k)
        self._wait(float(mv.get("margin", 0.3)))

    def go_place(self, i):
        pl = self._place(i)
        self.go_start(i)
        self.walk(i)
        self.log(f"Arrived at {pl['name'] or 'the place'}", "g")

    # ---- 3. 길 기록
    def record(self, i):
        """기준 장소(또는 반대쪽 기준 장소)로 간 뒤, 사용자가 걸어가는 키 입력을 기록 → 도착(F6 · 화면의 [도착])하면 저장
        W · A · S · D · Space 를 누르고 뗀 시각 + 로블록스 창 안 왼쪽 클릭 자리 · 처음 키를 누른 순간이 0초"""
        pl = self._place(i)
        name = pl["name"] or "Place"
        self.go_start(i)
        self.arrive_ev.clear()
        self._banner("record")
        rect = self._rect()
        self._set(msg=f"Recording the route to {name} — press F6 when you arrive", measuring={"place": i, "rec": True, "since": time.time()})
        self.log(f"Recording the route to {name} — walk with WASD · Space and press F6 on arrival (or the on-screen [Arrive]) · do not rotate the screen", "c")
        held = {k: macro.key_down_now(k) for k in REC_KEYS}     # 이미 누르고 있던 키는 뗀 뒤부터
        lb = macro.mouse_down_now("left")
        f6 = macro.key_down_now(ARRIVE_KEY)
        ev, t0, start = [], None, time.time()
        hwnd, refocus = macro.roblox_window_cached(1.0), 0.0
        while True:
            self._check()
            now = time.perf_counter()
            # 첫 키를 누르기 전까지: 다른 창(안내 띠 등)이 포커스를 가져갔으면 로블록스를 다시 맨 앞으로 (걷기 시작한 뒤엔 안 건드림)
            if t0 is None and hwnd and time.time() >= refocus:
                refocus = time.time() + 0.3
                if not macro.is_foreground(hwnd):
                    macro.focus(hwnd)
            for k in REC_KEYS:
                d = macro.key_down_now(k)
                if d == held[k]:
                    continue
                held[k] = d
                if t0 is None:
                    if not d:
                        continue
                    t0 = now
                ev.append([round(now - t0, 3), k, 1 if d else 0])
            d = macro.mouse_down_now("left")
            if d != lb:
                lb = d
                x, y = macro.cursor_pos()
                if d and rect[0] <= x < rect[0] + rect[2] and rect[1] <= y < rect[1] + rect[3]:   # 로블록스 창 안 클릭만
                    if t0 is None:
                        t0 = now
                    ev.append([round(now - t0, 3), "click", list(macro.to_ratio(x, y, rect))])
            f = macro.key_down_now(ARRIVE_KEY)
            if self.arrive_ev.is_set() or (f and not f6):
                break
            f6 = f
            if time.time() - start > REC_MAX:
                raise RuntimeError(f"Arrive was not pressed within {REC_MAX:g}s — route recording cancelled")
            time.sleep(0.004)
        if t0 is None or not ev:
            raise RuntimeError("No keys were pressed, so the route was not saved")
        end = round(time.perf_counter() - t0, 3)
        for k in REC_KEYS:                          # 도착할 때 아직 누르고 있던 키는 끝에서 뗌
            if held[k] and any(e[1] == k for e in ev):
                ev.append([end, k, 0])
        route = {"ev": ev, "len": round(end, 2)}
        if self.set_route:
            self.set_route(i, route)
        self.log(f"Saved the route to {name} ({round(end, 1):g}s · {len(ev)} inputs)", "g")
        return route
