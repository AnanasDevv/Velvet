# -*- coding: utf-8 -*-
"""
Velvet — 창 화면은 HTML/CSS 로 그리고, 윈도우 기본 Edge 엔진(앱 모드)으로 띄운다.
모드 · 플러그인 (본체에 없는 기능을 따로 넣는 확장) 은 mods.py

구조
  - 127.0.0.1 에만 열리는 작은 웹 서버가 화면 파일(web/)과 API(/api/...)를 제공
  - API 는 실행할 때마다 새로 만드는 비밀 토큰이 있어야 호출됨 (다른 프로그램/웹페이지 차단)
  - Edge 를 --app 모드 + 전용 프로필로 띄우고, 창이 닫히면 프로그램도 종료
"""
import json
import os
import re
import secrets
import subprocess
import tempfile
import sys
import threading
import time
import traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import core
import procs
import mods as modmod
import macro
import biome
import rejoin
import popping
import fishing
import move
import sell
import merchant
import crafter
import memmatch
from version import VERSION


class _AutocalStop(Exception):
    """Stopping calibration (cancelled · cannot continue) — positions measured so far are saved"""

APP_NAME = "VelvetMacro"
if getattr(sys, "frozen", False):
    WEB_DIR = Path(getattr(sys, "_MEIPASS", core.BASE)) / "web"
else:
    WEB_DIR = Path(__file__).resolve().parent / "web"
DATA_DIR = Path(os.environ.get("LOCALAPPDATA", str(core.BASE))) / APP_NAME
LOG_FILE = core.DATA_BASE / "app.log"
TOKEN = secrets.token_urlsafe(24)
WIN_W, WIN_H = 1392, 903               # 기본 창 크기 (가로:세로 비율)
MAX_BODY = 2 * 1024 * 1024            # 화면 → API 요청 최대 크기
# 화면(HTML)에 적용하는 보안 정책: 이 앱 파일만 실행 · 외부 주소 접속/불러오기 금지 · 다른 페이지 안에 못 띄움
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "font-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def write_crash(msg):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- 엔진 ↔ 화면 연결
class Bridge:
    def __init__(self):
        self.lock = threading.Lock()
        self.start_reset = None
        self.data = core.load_config()
        # 바이옴 매크로 · 매크로(매크로 탭)는 프로그램을 켤 때마다 꺼진 상태로 시작
        if (self.data.get("biome") or {}).get("enabled") or self.data.get("macro_on"):
            self.data["biome"]["enabled"] = False
            self.data["macro_on"] = False
            try:
                core.save_config(self.data)
            except Exception:
                pass
        macro.set_ocr_mode(self.data.get("ocr_engine"))
        self.cfg = core.Config(dict(self.data))
        self.seq = 0
        self.logs = deque(maxlen=1000)       # (seq, time, msg, color)
        # 모드 · 플러그인: 이벤트 · 모드가 만든 API 이름 → 모드 ID · 모드가 쓰는 config.json 키 (mods.py)
        self.hooks = modmod.Hooks(self._on_log)
        self.mod_apis, self.mod_keys, self.mods = {}, set(), []
        self.crash = None              # 로블록스가 갑자기 꺼졌을 때: {"until": 복귀 실행 시각}
        self.status = ("idle", "Idle")
        self.last_ping = 0.0

        core.Bus.on_log = self._on_log
        core.Bus.on_status = self._on_status
        # 바이옴 매크로: 로그는 항상 읽고(현재 바이옴 표시), 웹후크는 바이옴 매크로 토글이 켜져 있을 때만 (시작 버튼과 무관)
        # 안전 모드 (바이옴 설정): 서버 ID 가 1분 이상 그대로일 때만 바이옴 웹후크 · K 로 타이머 건너뜀
        self.biome = biome.BiomeWatcher(lambda: self.data.get("biome", {}),
                                        lambda: bool(self.data.get("biome", {}).get("enabled")),
                                        on_change=self._on_biome_change)
        # 매크로 탭 · 레어 바이옴 자동 팝핑 (내 서버)
        # 매크로 탭 · 자동 낚시 (제자리 낚시) — 매크로 버튼 + 켜기가 켜져 있는 동안 계속
        self.fisher = fishing.Fisher(self._mfish_cfg, self._on_log,
                                     on_user_stop=self._macro_user_stop)
        self.mpop = popping.MyServerPopper(lambda: self.data.get("pop", {}), self._mpop_cfg,
                                           self._on_log, before=lambda: self._fish_yield("mpop", 45),
                                           after=lambda: self.fisher.release("mpop"))
        # 매크로 탭 · 블러드 레인 자동 생성 (할로윈 이벤트): PUMPKIN MOON · GRAVEYARD 가 떠 있으면 Cursed Rune Fragment 1개 사용
        self.blood = popping.BloodRainer(lambda: self.data.get("pop", {}), self._mblood_cfg, self._on_log,
                                         before=lambda: self._fish_yield("blood", 45),
                                         after=lambda: self.fisher.release("blood"))
        self.blood_wait = False            # 블러드 레인이 다른 기능이 끝나길 기다리는 중
        self.blood_seen = None             # 마지막으로 처리한 PUMPKIN MOON · GRAVEYARD (바이옴 기록 한 줄) — 한 번 뜬 바이옴엔 한 번만
        self.urgent_lock = threading.Lock()   # 레어 바이옴 팝핑 · 블러드 레인이 같이 시작되지 않게
        # 이동: 기준 장소(리셋 · 카메라 정렬 · 줌) → 사용자가 기록한 키 입력(WASD · Space)을 그대로 눌러 장소로 감
        self.mover = move.Mover(lambda: self.data.get("base", {}), lambda: self.data.get("move", {}), self._on_log,
                                set_route=self._set_route, before=lambda: self._fish_yield("move", 45),
                                after=lambda: self.fisher.release("move"), banner=self._move_banner,
                                progress=self._banner_progress)
        # 판매: 자동 낚시 중 인벤토리가 가득 차면 물고기 판매 장소로 가서 팔고 낚시 장소로 돌아옴
        self.seller = sell.Seller(self.mover, self._mfish_cfg, lambda: self.data.get("move", {}), self._on_log)
        self.fisher.on_full = self._on_fish_full
        # 오토 아이템 사용: 쿨타임마다 Strange Controller · Biome Randomizer 사용 (자동 낚시는 잠깐 비켜줌)
        self.items = popping.ItemUser(lambda: self.data.get("pop", {}), lambda: self.data.get("base", {}),
                                      lambda: self.data.get("mitem", {}), self._on_log,
                                      before=lambda: self._fish_yield("items", 90, cancel=False),
                                      after=lambda: self.fisher.release("items"))
        # 상인 자동 구매: 일정 간격마다 채팅 확인 → 상인이 오면 Merchant Teleporter 로 가서 구매 (자동 낚시는 멈췄다가 다시 시작)
        self.merchant = merchant.Merchant(lambda: self.data.get("pop", {}), lambda: self.data.get("base", {}),
                                          lambda: self.data.get("mmerch", {}), self._on_log, on_done=self._on_merchant_done,
                                          on_cal=self._on_merchant_cal)
        self.merchant_pending, self.merchant_check_at = None, 0.0
        self.mpop_wait = False             # 레어 바이옴 팝핑이 다른 기능이 끝나길 기다리는 중
        # 포션 자동 제작: 알림에 'Auto Crafted' 가 뜨면 그 포션 이름으로 Stella 에게 가서 재료를 다시 채움 (자동 낚시는 멈췄다가 다시 시작)
        self.crafter = crafter.Crafter(lambda: self.data.get("mcraft", {}), self._on_log, self.seller._borrow,
                                       lambda: self._place_of("mcraft", "craft_spot"))
        self.craft_pending, self.craft_check_at, self.craft_seen, self.craft_warned = None, 0.0, {}, False
        # 오토 메모리 매치: 매크로를 켜면 메모리 매치 장소로 가서 확인 · 쿨타임이면 남은 시간 뒤에 다시 (자동 낚시는 멈췄다가 다시 시작)
        self.matcher = memmatch.Matcher(lambda: self.data.get("mmatch", {}), self._on_log, self.seller._borrow,
                                        lambda: self._place_of("mmatch", "match_spot"))
        # 자동 낚시가 계속 헛돌면(낚시 자리를 못 찾음 · 팔 물고기가 없는데 가득 참) 멈춰 둠 — F3 으로 매크로를 다시 켜면 풀림
        self.fish_block, self.fish_fails, self.zero_sells = None, 0, 0
        self.fish_retry_at, self.fish_backoff = 0.0, 0     # 막혔을 때 다시 시도할 시각 · 쉬는 시간 (초)
        self.fisher.on_start = self._on_fish_start
        self.play = rejoin.PlayClicker(lambda: self.data.get("play", {}), self._on_log,
                                       on_ingame=self._on_ingame, on_fail=self._on_play_fail)
        # 매크로 복귀 (로블록스가 꺼졌을 때 복구 · 모드가 다른 서버에 들어갔다 돌아올 때): 로블록스 전부 종료 → 1초 → 내 브섭 링크 → Play
        # 모드 일이 도는 동안은 매크로(자동 낚시 등)가 쉬고, 내 서버로 돌아오면 입장 후 대기 뒤 다시 켜짐
        self.resume_at = 0.0                # 이 시각 전엔 매크로를 다시 켜지 않음 (복귀 직후 게임이 다 뜰 때까지)
        self.ret = rejoin.Returner(self._ret_cfg, self._on_log, self.play,
                                   kill=core.kill_roblox, launch=core.open_link)
        self.ret_fails, self.ret_watch = 0, None   # 복귀 Play 실패 횟수 · 복귀 실패 뒤 직접 들어갔는지 보는 로그 감시
        self.ret_cause = None               # "crash": 로블록스가 꺼져서 하는 복구 (끝나면 하던 대로 · 모드 일은 다시 안 함)
        self.crash_warned = None            # 자동 복구를 못 하는 이유를 한 번만 알림
        # mod_hold: 모드가 원래 매크로를 멈춰 둠 (모드가 대신 할 일을 하는 동안) — 매크로를 다시 켜거나 모드가 풀면 다시 시작
        self.mod_hold = False
        # 서버 체크 (디스코드 봇 /서버 체크): 도는 동안은 매크로가 비켜 줌 (메뉴를 열고 닫는 몇 초)
        self.ps_busy = False
        self.screen_gate = threading.Lock()
        self.manual_screen = None
        self.sell_test_thread = None
        self.locked_keys = {"stats", "mods", "discord"}  # 화면(set_config)에서 못 바꾸는 키 — 엔진 · 모드만 씀
        self.afk_at = time.time()           # AFK 방지 점프: 마지막으로 점프한 시각
        self.craft_busy = False             # Auto Crafted 알림 확인(OCR)이 도는 중
        # 통계 (Velvet 탭): 이번 실행은 기능마다 센 값 · 올타임은 그만큼씩 더해서 설정 파일에 (바뀐 뒤 1분마다 · 끌 때)
        self.started = time.time()
        self.stat_seen, self.stat_dirty = {}, 0.0
        macro.RESET_WHEN_STOPPED[0] = lambda: (self.mpop_wait or self.blood_wait) and bool(self.data.get("macro_on"))
        self.biome.start()                  # 바이옴 변경 콜백이 위 실행기들을 쓰므로 맨 마지막에 시작
        threading.Thread(target=self._macro_loop, daemon=True).start()
        threading.Thread(target=self._hotkey_loop, daemon=True).start()
        threading.Thread(target=self._afk_loop, daemon=True).start()
        threading.Thread(target=self._upkeep_loop, daemon=True).start()
        self.online = None                  # 사용자 수: Velvet 전용 서버가 아직 없어서 상시 '--'
        self._trim_at = 0.0                 # 마지막 램 정리 시각 (upkeep)
        self._rlog_at = 0.0                 # 마지막 로블록스 로그 자동 정리 시각 (upkeep)
        self.biome_seen = {}                # 이번 실행 바이옴 감지 횟수 (바이옴 바뀔 때마다 +1)
        self.save_lock = threading.Lock()   # 설정 저장(스냅샷 생성부터 파일 교체까지) 순서 유지
        self.routes_version = 0             # 장소 · 길이 바뀔 때마다 +1 — 화면이 오래된 목록을 덮지 않게
        self.macro_since = time.time() if self.data.get("macro_on") else 0.0

    # 엔진 콜백 (작업 스레드에서 옴)
    def _next(self):
        self.seq += 1
        return self.seq

    def _on_log(self, msg, color=""):
        with self.lock:
            self.logs.append((self._next(), time.time(), msg, color))

    def _on_status(self, state, text=""):
        with self.lock:
            self.status = (state, text or state)

    def _save(self):
        # 스냅샷 생성부터 파일 교체까지 순서를 유지한다.
        with self.save_lock:
            with self.lock:
                self.data = core.normalize(self.data)
                data = dict(self.data)
            macro.set_ocr_mode(data.get("ocr_engine"))
            self.cfg.set_data(data)
            try:
                core.save_config(data)
                self.cfg.mtime = core.CONFIG_PATH.stat().st_mtime
            except Exception as e:
                self._on_log(f"Failed to save settings: {e}", "r")
                return False
        return True

    def _mod_busy(self, kind):
        """Mod work is running (busy in mods.Hooks)"""
        return self.hooks.any("busy", kind)

    def _mod_active(self):
        return self.hooks.any("active")

    # ---------------- API ----------------
    # ---- 기능별 설정 + 매크로 기준 위치 (여러 기능이 같이 쓰는 위치는 base 에 하나만 저장)
    def _mpop_cfg(self):
        """Rare biome auto popping (own server) settings + inventory position · OCR area of the base position"""
        b = self.data.get("base", {})
        return dict(self.data.get("mpop", {}), **{k: b.get(k) for k in (*core.BASE_INV_KEYS, "ocr_region")})

    def _mblood_cfg(self):
        """Auto Blood Rain settings + inventory position · OCR area of the base position"""
        b = self.data.get("base", {})
        return dict(self.data.get("mblood", {}), **{k: b.get(k) for k in (*core.BASE_INV_KEYS, "ocr_region")})

    def _mfish_cfg(self):
        """Auto fishing settings + notice area · dialog of shared positions"""
        b = self.data.get("base", {})
        return dict(self.data.get("mfish", {}), notice_region=b.get("notice_region"), dialog_pos=b.get("dialog_pos"))

    def api_state(self, _):
        with self.lock:
            out = {"config": self.data, "status": list(self.status), "version": VERSION}
        out["mods"] = modmod.listing(self)
        self.hooks.emit("state", out)
        return out

    # ---------------- 로블록스가 갑자기 꺼짐 (매크로 · 모드 작동 중) ----------------
    # 매크로(F3)나 모드가 켜져 있고, 매크로가 일부러 끈 게 아닌데 로블록스 창이 사라지면:
    #   오른쪽 아래 알림 + 소리 → 10초 뒤 자동 복구(매크로 복귀). 그 전에 [대기] 를 누르면 일부러 끈 걸로 보고 복귀 안 함
    #   복구가 끝나면 하던 대로 (매크로가 켜져 있으면 다시 시작)
    CRASH_WAIT = 10.0

    def _ret_cfg(self):
        """Return settings — uses the biome macro PS link if the own-server link is empty"""
        r = dict(self.data.get("ret") or {})
        if not (r.get("ps_link") or "").strip():
            r["ps_link"] = ((self.data.get("biome") or {}).get("ps_link") or "").strip()
        return r

    def _recover_missing(self):
        """Settings needed for auto recovery that are empty"""
        pl = self.data.get("play") or {}
        miss = [n for n, ok in (("My PS link (return settings)", self._ret_cfg().get("ps_link")),
                                ("Play button position (Recovery · Game entry)", pl.get("pos")),
                                ("Click to skip button position (Recovery · Game entry)", pl.get("skip_pos"))) if not ok]
        return miss

    def _crash_watch(self):
        seen, gone_since = False, None
        while True:
            time.sleep(0.5)
            try:
                if getattr(self, "_crash_reset", False):   # [대기] 를 누름 → 로블록스가 다시 켜질 때까지 감시 안 함
                    self._crash_reset = False
                    seen, gone_since = False, None
                now = time.time()
                present = bool(macro.roblox_window_cached(0.5))
                active = self._mod_active() or bool(self.data.get("macro_on"))
                busy = (self.ps_busy or self.manual_screen or self.ret.running() or self.play.running() or self.mpop.running()
                        or now < core.EXPECT_CLOSE["until"] or self._mod_busy("crash"))
                if present:
                    seen, gone_since = True, None
                    if self.crash:                     # 다시 켜짐 → 알림 취소
                        self.crash = None
                    continue
                if not active or busy:
                    seen, gone_since = False, None     # 꺼진 상태 · 매크로가 일부러 끄는 중엔 감시 안 함
                    if self.crash and not active:
                        self.crash = None
                    continue
                if self.crash:
                    if now >= self.crash["until"]:
                        self.crash = None
                        seen = False
                        self._on_log("Roblox did not come back up — running auto recovery (macro return)", "y")
                        self.ret_cause = "crash"
                        self.ret.start("Roblox closed")
                    continue
                if not seen:
                    continue
                gone_since = gone_since or now
                if now - gone_since >= 1.5:            # 잠깐 사라졌다 다시 뜨는 경우는 무시
                    miss = self._recover_missing()
                    if miss:                           # 복구할 방법이 없으면 알림만 (한 번)
                        seen = False
                        if self.crash_warned != miss:
                            self.crash_warned = miss
                            self._on_log("Roblox closed — no auto recovery · required settings: " + ", ".join(miss), "n")
                        continue
                    self.crash_warned = None
                    self.crash = {"until": now + self.CRASH_WAIT}
                    self._on_log(f"Roblox closed unexpectedly — auto recovery in {self.CRASH_WAIT:g}s (cancels if you press Wait)", "y")
                    self._alarm()
            except Exception as e:
                write_crash(f"crash watch: {e}")

    @staticmethod
    def _alarm():
        try:
            import winsound
            winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS | winsound.SND_ASYNC)
        except Exception:
            pass

    def api_crash_cancel(self, _):
        self._crash_reset = True
        if self.crash:
            self.crash = None
            self._on_log("Return cancelled — treated as intentionally stopped and waits", "c")
        return {"ok": True}

    # ---------------- 통계 (Velvet 탭) ----------------
    STAT_SAVE_EVERY = 60.0

    def _stat_session(self):
        """This run's records (counted since each feature was turned on)"""
        f, u = dict(self.fisher.stats), dict(self.items.used)
        out = {"fish_success": int(f.get("success", 0)), "fish_junk": int(f.get("junk", 0)),
                "fish_fail": int(f.get("fail", 0)), "fish_full": int(f.get("full", 0)),
                "item_strange": int(u.get("strange", 0)), "item_randomizer": int(u.get("randomizer", 0)),
                "blood_used": int(self.blood.used),
                "merch_bought": int(self.merchant.bought), "crafted": int(self.crafter.crafted),
                "match_played": int(self.matcher.played), "match_ads": int(self.matcher.ads)}
        for extra in self.hooks.emit("stats"):
            if isinstance(extra, dict):
                out.update({str(k): int(v or 0) for k, v in extra.items()})
        # 바이옴 감지 횟수 (이번 실행) — 올타임은 _stats 가 data['stats'] 에서 가져감
        out["biome_all"] = sum(self.biome_seen.values())
        for k, v in self.biome_seen.items():
            out["biome_" + str(k)] = int(v)
        return out

    def _stats(self, save=True):
        """This run · all-time — all-time gains what this run gains (saved a minute after each change)"""
        now = self._stat_session()
        with self.lock:
            st = self.data.get("stats")
            if not isinstance(st, dict):
                st = self.data["stats"] = {}
            changed = False
            for k, v in now.items():
                d = v - self.stat_seen.get(k, 0)
                if d > 0:
                    st[k] = int(st.get(k, 0) or 0) + d
                    changed = True
            self.stat_seen = now
            if changed:
                st.setdefault("since", time.time())
                self.stat_dirty = self.stat_dirty or time.time()
            all_ = {k: int(st.get(k, 0) or 0) for k in now}
            since = st.get("since")
        if save and self.stat_dirty and time.time() - self.stat_dirty >= self.STAT_SAVE_EVERY:
            self.stat_dirty = 0.0
            self._save()
        return {"session": now, "all": all_, "since": since, "started": self.started}

    def save_stats(self):
        """On close: saves all-time records that were not saved yet"""
        self._stats(save=False)
        if self.stat_dirty:
            self.stat_dirty = 0.0
            self._save()

    def api_poll(self, p):
        self.last_ping = time.time()
        since = int(p.get("since", 0))
        roblox = bool(macro.roblox_window_cached(2.0))     # 창 검색은 잠금 밖에서, 2초 동안 재사용
        stats = self._stats()
        play, bio, ret = self.play.snapshot(), self.biome.state(), self.ret.snapshot()
        mpop, mblood = self.mpop.snapshot(), self.blood.snapshot()
        mfish = self.fisher.snapshot()
        mv = self.mover.snapshot()
        mv["routes_version"] = self.routes_version
        with self.lock:
            # 새로 생긴 것만 (번호가 늘어나는 순서로 쌓여 있어서 뒤에서부터 보다가 멈춤 — 0.3초마다 1000개를 다 훑지 않게)
            logs = []
            for s, t, m, c in reversed(self.logs):
                if s <= since:
                    break
                logs.append({"seq": s, "time": t, "msg": m, "color": c})
            logs.reverse()
            out = {"seq": self.seq, "logs": logs, "status": list(self.status),
                    "play": play, "ret": ret, "mpop": mpop, "mblood": mblood, "mfish": mfish, "roblox": roblox,
                    "move": mv, "mitem": self.items.snapshot(), "mmerch": self.merchant.snapshot(), "mcraft": self.crafter.snapshot(), "mmatch": self.matcher.snapshot(), "macro_on": bool(self.data.get("macro_on")),
                    "crash": {"left": max(0.0, self.crash["until"] - time.time())} if self.crash else None,
                    "biome": bio, "stats": stats, "biomes": sorted(biome.TARGET_BIOMES)}
        self.hooks.emit("poll", out, since)
        return out

    def api_set_config(self, p):
        patch = p.get("patch") or {}
        allowed = (set(core.DEFAULT_CONFIG) | self.mod_keys) - self.locked_keys
        with self.lock:
            for k, v in patch.items():
                if k == "move" and isinstance(v, dict):
                    # 길과 선택 좌표는 전용 API 에서만 변경한다 (이동 · 기록 중에 화면이 목록을 통째로 덮는 사고 방지)
                    self.data["move"].update({key: v[key] for key in core.MOVE_DEFAULT
                                              if key in v and key not in ("places", "quest_exit_pos")})
                elif k in allowed and k not in ("macro_on", "move"):
                    self.data[k] = v
        if "macro_on" in patch and "macro_on" in allowed and bool(patch["macro_on"]) != bool(self.data.get("macro_on")):
            self._set_macro(bool(patch["macro_on"]), "Macro button")
        else:
            self._save()
        return {"config": self.data}

    # ---------------- 게임 입장 (Play 버튼) · 복귀 ----------------
    def _on_ingame(self, path, reason):
        if reason == "Return":
            self.ret_fails, self.ret_watch = 0, None
            self._after_return("Macro return complete — joined the own server")
        else:                               # 모드가 다른 서버로 들어감
            self.hooks.emit("ingame", path, reason)

    def _after_return(self, head):
        """Back to the own server: after waiting, restarts the original macro (a mod does it instead if it has work to do)"""
        r = self.data.get("ret", {})
        wait = float(r.get("start_wait", 7.5))
        self.resume_at = time.time() + wait          # 게임이 다 뜰 때까지 기다렸다가
        self.afk_at = time.time()
        cause, self.ret_cause = self.ret_cause, None
        if cause == "crash":                         # 로블록스가 꺼져서 복구함 → 하던 대로 (모드 일은 다시 안 함)
            on = bool(self.data.get("macro_on")) and not self.mod_hold
            self._on_log("Auto recovery complete — joined the own server" + (f" · macro restarts in {wait:g}s" if on else ""), "g")
            return
        if self.hooks.any("after_return", head, wait):
            return
        self.mod_hold = False
        self._on_log(f"{head} · macro restarts in {wait:g}s", "g")

    RET_RETRY = 2                           # 복귀 Play 가 실패했을 때 다시 복귀하는 횟수

    def _on_play_fail(self, reason):
        if reason != "Return":               # 모드가 들어가려던 서버에 못 들어감
            self.hooks.emit("play_fail", reason)
        else:              # 내 서버 입장을 확인 못 함 → 다시 복귀 (몇 번까지) · 그래도 안 되면 매크로는 멈춘 채로
            self.ret_fails += 1
            if self.ret_fails <= self.RET_RETRY:
                self._on_log(f"Macro return failed — own server entry not confirmed · returning again ({self.ret_fails}/{self.RET_RETRY})", "y")
                self.ret.start("Trying to return again")
                return
            self.ret_fails = 0
            self.ret_watch = rejoin.LogWatch()       # 지금부터 게임 입장이 확인되면 매크로 다시 시작
            self._on_log("Macro return failed — the macro stays stopped · join the own server yourself or press F3 to restart the macro", "r")

    # ---------------- 매크로 탭 · 자동 낚시 ----------------
    def _macro_loop(self):
        """1초마다: 매크로 버튼 + 자동 낚시 켜기 + 로블록스 창 있음
        + 다른 일(모드 · 복귀 · Play 클릭 · 복귀 후 대기) 없음 → 자동 낚시 돌림, 아니면 멈춤 (돌아오면 다시 켜짐)"""
        warned, paused = None, False
        while True:
            time.sleep(1.0)
            if not self.screen_gate.acquire(blocking=False):
                continue
            try:
                mf = self.data.get("mfish", {})
                mi = self.data.get("mitem", {})
                want_items = bool(self.data.get("macro_on") and mi.get("enabled"))
                mm = self.data.get("mmerch", {})
                want_merch = bool(self.data.get("macro_on") and mm.get("enabled"))
                want_craft = bool(self.data.get("macro_on") and (self.data.get("mcraft") or {}).get("enabled"))
                want_match = bool(self.data.get("macro_on") and (self.data.get("mmatch") or {}).get("enabled"))
                want_blood = bool(self.data.get("macro_on") and (self.data.get("mblood") or {}).get("enabled"))
                want = bool(self.data.get("macro_on") and mf.get("enabled")) or want_items or want_merch or want_craft or want_match \
                    or want_blood
                rw = self.ret_watch
                if rw is not None and not self.ret.running() and not self.play.running() and rw.in_game():
                    self.ret_watch = None                    # 복귀 실패 뒤 직접 게임에 들어감 → 기다렸다가 매크로 다시 시작
                    self._after_return("Game entry check")
                busy = self.ret.running() or self.play.running() or time.time() < self.resume_at \
                    or self.ret_watch is not None or self._mod_busy("macro") or self.ps_busy
                away = busy or self.mod_hold
                if want and away and not paused:
                    paused = "ps" if self.ps_busy else True
                    if self.ps_busy:
                        self._on_log("Server check running — macro pauses (resumes after)", "c")
                    elif self.mod_hold:
                        self._on_log("A mod is holding the macro stopped — it starts again when the macro is turned back on", "c")
                    else:
                        self._on_log("Busy with something else (return · mod) — macro pauses (resumes after)", "c")
                elif paused and (not want or not away):
                    was, paused = paused, False
                    if want:
                        self._on_log("Server check done — macro restarts" if was == "ps" else "Own server — macro restarts", "g")
                ok = want and not away and bool(macro.roblox_window_cached(2.0))
                startup = self.start_reset
                if startup is not None:
                    if not away and macro.roblox_window_cached(1.0):
                        self._run_start_reset(startup)
                    continue
                now = time.time()
                if self.merchant_pending and now - self.merchant_pending[1] > 180:
                    self.merchant_pending = None             # 상인이 떠났을 시간
                if self.craft_pending and now - self.craft_pending[1] > 300:
                    self.craft_pending = None
                # 끄거나 다른 일(다른 서버 접속 등)이 생기면 하던 기능을 멈춤 (테스트는 끝까지)
                if self.merchant.running() and self.merchant.job == "buy" and (away or not want_merch):
                    self.merchant.stop()
                if self.crafter.running() and not self.crafter.test and (away or not want_craft):
                    self.crafter.stop()
                if self.matcher.running() and not self.matcher.test and (away or not want_match):
                    self.matcher.stop()
                if self.items.running() and not self.items.test and (away or not want_items):
                    self.items.stop()
                if self.blood.running() and not self.blood.test and (away or not want_blood):
                    self.blood.stop()
                if ok and want_match and now >= self.matcher.next_at and self._place_of("mmatch", "match_spot") is None:
                    self.matcher.next_at = now + 600         # 장소가 없으면 낚시를 멈추지 않고 알림만 (10분마다)
                    self._on_log("Not doing auto memory match — record the route in Macro settings → Auto memory match → Movement", "n")
                # ---- 긴급: 블러드 레인 자동 생성 — PUMPKIN MOON · GRAVEYARD 가 떠 있으면 그 바이옴에 한 번 (하던 단일성 기능은 멈추고 먼저)
                if ok and want_blood and not self._emergency():
                    occ = self._blood_due()
                    if occ:
                        self.blood_seen = occ
                        miss = popping.Popper.missing(self._mblood_cfg())
                        if miss:
                            self._on_log(f"Not doing Auto Blood Rain — shared positions needed: {', '.join(miss)}", "n")
                        else:
                            self._urgent_start(occ[1], "blood")
                            continue
                # ---- 단일성 기능: 자리가 비어 있고 긴급(레어 바이옴 팝핑 · 블러드 레인)이 없으면 신호가 온 순서대로 하나만
                holder, wants = self._single_running(), self._single_wants(ok, want_merch, want_craft, want_match, want_items) if ok else []
                if wants and holder is None and not self._emergency():
                    name, start = wants[0]
                    if name != "items" and self.fisher.running():
                        self.fisher.stop()                   # 다른 곳으로 가야 해서 낚시는 끝냄 (돌아오면 낚시 장소로 다시 감)
                    else:
                        start()
                    continue
                # ---- 가벼운 확인 (자리를 안 씀): 상인 도착 채팅 · Auto Crafted 알림
                if ok and want_merch and holder is None and not self._emergency() and not self.merchant.running() \
                        and now - self.merchant_check_at >= float(mm.get("check_sec", 15)):
                    self.merchant_check_at = now
                    self.merchant.start_job("check")
                if ok and want_craft and not self.crafter.running() and not self.craft_pending and not self.craft_busy \
                        and now - self.craft_check_at >= 2.0:
                    self.craft_check_at, self.craft_busy = now, True    # 글자 읽기(OCR)는 오래 걸릴 수 있어서 따로 (매크로 루프가 안 멈추게)
                    threading.Thread(target=self._craft_notice_bg, daemon=True).start()
                # ---- 상시 기능: 자동 낚시 (단일성 · 긴급 기능이 없을 때만)
                want = bool(self.data.get("macro_on") and mf.get("enabled"))
                ok = ok and want
                if want and fishing.Fisher.missing(mf):
                    ok = False
                    miss = ", ".join(fishing.Fisher.missing(mf))
                    if warned != miss:
                        warned = miss
                        self._on_log(f"Not auto fishing — positions needed (Macro settings → Auto fishing): {miss}", "n")
                else:
                    warned = None
                if self.fisher.reels != getattr(self, "_reels_seen", 0):   # 낚시가 잘 되면 실패 횟수 · 다시 시도 간격은 처음부터
                    self._reels_seen, self.fish_fails, self.zero_sells, self.fish_backoff = self.fisher.reels, 0, 0, 0
                if self.fish_block and ok and now >= self.fish_retry_at:   # 막힌 뒤 기다렸으면: 리셋 → 낚시 장소로 다시 가서 시도
                    self._on_log(f"Retrying auto fishing ({self.fish_block}) — resetting and moving to the fishing spot again", "c")
                    self.fish_block, self.fish_fails, self.zero_sells = None, 0, 0
                if self.fish_block:
                    ok = False
                if ok and not self.fisher.running() and self.fisher.failed:     # 낚시 화면을 못 찾고 멈췄음 → 바로 다시 켜기는 한 번만
                    self.fisher.failed = False
                    self.fish_fails += 1
                    if self.fish_fails >= 2:
                        self._block_fish("No fishing screen")
                        ok = False
                if ok and not self.fisher.running() and holder is None and not wants and not self._emergency():
                    self.fisher.start()
                elif not ok and self.fisher.running():
                    self.fisher.stop()
            except Exception as e:
                write_crash(f"macro loop: {e}")
            finally:
                self.screen_gate.release()

    # 기능 분류
    #  · 긴급: 레어 바이옴 자동 팝핑 · 블러드 레인 자동 생성 — 하던 단일성 기능을 멈추고 먼저 (끝나면 다시)
    #          둘이 겹치면 레어 바이옴 팝핑이 먼저 (블러드 레인을 멈춤)
    #  · 상시: 자동 낚시 — 켜 두면 계속 · 단일성 · 긴급 기능이 자리를 쓰는 동안은 비켜 줌
    #  · 단일성: 상인 자동 구매 · 포션 자동 제작 · 오토 메모리 매치 · 오토 아이템 사용
    #           신호가 오면 한 번 하고 끝 · 자리는 하나라서 한 번에 하나만 (먼저 온 것부터, 끝날 때까지 다른 건 대기)
    def _emergency(self):
        return self.mpop.running() or self.mpop_wait or self.blood.running() or self.blood_wait

    CALS = (("_autocal_running", "_autocal_stop"), ("_sellcal_running", "_sellcal_stop"),
            ("_merchcal_running", "_merchcal_stop"), ("_craftcal_running", "_craftcal_stop"),
            ("_matchcal_running", "_matchcal_stop"))

    def _cal_running(self):
        return any(getattr(self, flag, False) for flag, _ in self.CALS)

    def _single_running(self):
        """One-shot feature using the spot now (including things pressed directly like movement tests · calibration) → name or None"""
        for name, busy in (("sell_test", bool(self.sell_test_thread and self.sell_test_thread.is_alive())),
                           ("merchant", self.merchant.buying()), ("craft", self.crafter.running()),
                           ("match", self.matcher.running()), ("items", self.items.running()), ("move", self.mover.running()),
                           ("cal", self._cal_running())):
            if busy:
                return name
        return None

    def _fish_yield(self, who, timeout, cancel=True):
        """자동 낚시에게 자리를 달라고 함 → 비켜줬으면(또는 안 돌고 있으면) True
        cancel(급함): 낚시 장소 · 판매 장소로 걷는 중이면 중간에 비켜줄 수 없어서 낚시를 바로 끔
        시간 안에 안 비켜줘도 낚시를 끔 — 끈 낚시는 그 기능이 끝난 뒤 매크로 루프가 다시 켬 (낚시 장소로 다시 감)"""
        f = self.fisher
        if not f.running():
            return True
        walking = bool(self.mover.state.get("ext"))
        if not (cancel and walking):
            if f.hold(timeout, cancel=cancel, who=who):
                return True
            if not f.running():
                return True
            self._on_log(f"Auto fishing did not free the spot within {timeout:g}s — turning fishing off and going first", "y")
        else:
            self._on_log("Auto fishing is moving or selling — stop fishing first (it resumes after)", "y")
        walking = bool(self.mover.state.get("ext"))
        f.stop()
        t = f.thread
        if t is not None:
            t.join(10)
        if f.running():
            return False
        if walking:
            macro.respawn()                 # 걷다가 · 판매 상점 앞에서 멈춤 → 리셋 (열린 상점 창 닫기)
        return True

    def _single_wants(self, ok, want_merch, want_craft, want_match, want_items):
        """One-shot features waiting for their spot [(name, start fn)] — in the order the signals arrive (merchant → potion → memory match → item)"""
        out, now = [], time.time()
        if want_merch and self.merchant_pending:
            def merch(name=self.merchant_pending[0]):
                self.merchant_pending = None
                self.merchant.start_job("buy", name)
            out.append(("merchant", merch))
        if want_craft and self.craft_pending:
            def craft(name=self.craft_pending[0]):
                self.craft_pending = None
                self.crafter.start_job(name)
            out.append(("craft", craft))
        if want_match and now >= self.matcher.next_at and self._place_of("mmatch", "match_spot") is not None:
            out.append(("match", self.matcher.start_job))
        if want_items:
            due = self.items.due(now)
            if due:
                out.append(("items", lambda: self.items.start(due)))
        return out

    def _block_fish(self, why):
        """Auto fishing keeps spinning → rests briefly, resets, goes back to the fishing spot and tries again (the rest starts at 30 seconds and grows with each failure · up to 5 minutes)"""
        self.fish_backoff = min(300, max(30, self.fish_backoff * 2))
        self.fish_block, self.fish_retry_at = why, time.time() + self.fish_backoff
        self._on_log(f"Auto fishing stopped ({why}) — resets in {self.fish_backoff}s, then goes back to the fishing spot and tries again", "r")

    # ---------------- 게임 화면을 쓰는 수동 요청 (위치 지정 · 자동 보정 · 테스트) ----------------
    PS_STOP_WAIT = 12.0                     # 하던 기능이 멈출 때까지 기다리는 최대 시간 (초)

    # 게임 화면을 쓰는 수동 요청은 매크로 · 모드가 화면을 잠깐씩 쓰는 것과 겹치지 않게 순서를 지킨다.
    SCREEN_REQUESTS = frozenset("""
        ret_test play_test mpop_test mfish_autocal sell_autocal mmerch_autocal sell_test
        move_base move_base_rev move_quest_pick move_place move_record mpop_ocr_test
        mfish_check mblood_test mitem_test mcraft_test mcraft_autocal mmatch_autocal
        mmatch_boardcal mmatch_test mmerch_buy_test pick_point pick_region play_pos ocr_test
    """.split())

    SCREEN_WAIT = 3.0                       # 버튼 요청이 화면 사용권을 기다리는 시간 (초)

    def screen_request(self, fn, payload):
        name = fn.__name__
        cancel = {"api_mfish_autocal": "_autocal_stop", "api_sell_autocal": "_sellcal_stop",
                  "api_mmerch_autocal": "_merchcal_stop", "api_mcraft_autocal": "_craftcal_stop",
                  "api_mmatch_autocal": "_matchcal_stop"}
        event = getattr(self, cancel.get(name, ""), None)
        if self.manual_screen == name and event is not None:   # 도는 중인 자동 보정 버튼을 한 번 더 누름 → 취소
            event.set()
            return {"error": "Cancelling calibration"}
        # 매크로가 1초마다 잠깐씩 화면 사용권을 잡음 → 바로 포기하지 않고 잠깐 기다림 (타이밍이 겹쳐서 나던 'In use' 오류)
        if not self.screen_gate.acquire(timeout=self.SCREEN_WAIT):
            return {"error": "The game screen is in use by another feature"}
        try:
            self.manual_screen = name
            if (self._single_running() or self._emergency() or self.ret.running() or self.play.running()
                    or self._mod_busy("macro") or self.merchant.running()):
                return {"error": "The game screen is in use by another feature"}
            if self.fisher.running():
                self.fisher.stop()
                self.fisher.thread.join(self.PS_STOP_WAIT)
                if self.fisher.running():
                    return {"error": "Auto fishing has not stopped yet"}
            return fn(payload)
        finally:
            self.manual_screen = None
            self.screen_gate.release()

    def _ps_others(self):
        """Things that must stop before the game screen is used (if still running)"""
        return [n for n, r in (("Auto fishing", self.fisher.running()), ("Merchant", self.merchant.running()),
                               ("Potion crafting", self.crafter.running()), ("Memory match", self.matcher.running()),
                               ("Item use", self.items.running()), ("Blood Rain", self.blood.running()),
                               ("Moving", self.mover.running())) if r]

    START_RESET_TRIES = 5                   # 시작 재설정이 이만큼 실패하면 재설정 없이 시작

    def _run_start_reset(self, startup):
        # The scheduler already owns screen_gate. Biome-triggered jobs use urgent_lock.
        with self.urgent_lock:
            if startup.is_set() or self._emergency() or self._single_running() or self._ps_others():
                return
            if macro.key_down_now("f7"):
                self._macro_user_stop()
                return
            # 실패 (로블록스 창을 앞으로 못 가져옴 등) 하면 2 · 4 · 6 · 8초 뒤 다시 · 5번 실패하면 재설정 없이 시작 (1초마다 창을 계속 뺏지 않게)
            if time.time() < getattr(startup, "retry_at", 0):
                return
            if not macro.respawn(startup, startup=True):
                if startup.is_set():
                    return
                startup.tries = getattr(startup, "tries", 0) + 1
                if startup.tries >= self.START_RESET_TRIES:
                    self._on_log("Could not reset the start (could not bring the Roblox window forward) — starting without a reset", "y")
                    with self.lock:
                        if self.start_reset is startup:
                            self.start_reset = None
                    return
                if startup.tries == 1:
                    self._on_log("Could not reset the start (could not bring the Roblox window forward) — trying again shortly", "y")
                startup.retry_at = time.time() + 2.0 * startup.tries
                return
            if startup.wait(max(0.0, float(self.data.get("move", {}).get("reset_wait", 3.5)))):
                return
            with self.lock:
                if self.start_reset is startup:
                    self.start_reset = None

    def _set_macro(self, on, why="F3"):
        """Turn the macro button on or off (F3 · same as the on-screen button)"""
        self.fish_block, self.fish_fails, self.zero_sells, self.fish_backoff = None, 0, 0, 0
        self.ret_watch = None               # 복귀 실패로 멈춰 둔 것도 풂
        if on:
            self.mod_hold = False           # 모드가 멈춰 둔 것도 풂
        with self.lock:
            if on and not self.data.get("macro_on"):
                self.start_reset = threading.Event()
            elif not on and self.start_reset is not None:
                self.start_reset.set()
                self.start_reset = None
            self.data["macro_on"] = bool(on)
        self._save()
        if not on:
            self.mpop.stop()
            self.blood.stop()
            self.fisher.stop()
            self.items.stop()
            self.merchant.stop()
            self.crafter.stop()
            self.craft_pending = None
            self.matcher.stop()
        else:
            self.matcher.next_at = 0.0          # 켤 때마다 메모리 매치를 한 번 확인
        self._on_log(f"{why} — macro {'on' if on else 'off'}", "y" if not on else "g")
        self.macro_since = time.time() if on else 0.0
        self.hooks.emit("macro", bool(on))

    def _hotkey_loop(self):
        """F3: 매크로 켜기 · 끄기 (어느 창에 있든) · K: 안전 모드 타이머 건너뛰기 (로블록스가 앞에 있을 때)
        화면 위 가운데 현재 행동 (매크로 작동 중 · 안전 모드로 바이옴 알림을 붙잡는 중) — 이동 · 자동 보정 띠가 떠 있을 땐 그 띠만"""
        was, was_k, tick, status = False, False, 0, None
        while True:
            time.sleep(0.05)
            try:
                down = macro.key_down_now("f3")
                if down and not was:
                    self._set_macro(not self.data.get("macro_on"))
                was = down
                kd = macro.key_down_now("k")
                if kd and not was_k and self.biome.holding() \
                        and macro.is_foreground(macro.roblox_window_cached(1.0)) and self.biome.skip_safe():
                    tick = -1                                # 바로 다시 그림
                was_k = kd
                tick += 1
                if tick % 4:
                    continue
                other = (getattr(self, "_mv_banner", None) is not None and self._mv_banner.poll() is None) \
                    or getattr(self, "_autocal_running", False) or getattr(self, "_sellcal_running", False)
                show = (bool(self.data.get("macro_on")) or self._safe_wait()) and not other
                s_alive = status is not None and status.poll() is None
                if show:
                    if s_alive and getattr(status, "_off_at", 0):
                        status._off_at = 0                   # 사라지는 중에 다시 켬 → 다시 보임
                    if tick % 8 == 0 or not s_alive:
                        self._write_status()
                    if not s_alive:
                        status = self._status_proc()
                elif s_alive:
                    # 꺼짐 → 창이 0.3초 동안 서서히 사라지고 스스로 끝남 · 2초 안에 안 끝나면 끔
                    if not getattr(status, "_off_at", 0):
                        status._off_at = time.time()
                        try:
                            self.STATUS_FILE.write_text(json.dumps({"on": False}), encoding="utf-8")
                        except OSError:
                            pass
                    elif time.time() - status._off_at > 2:
                        status.kill()
                        status = None
            except Exception as e:
                write_crash(f"hotkey loop: {e}")
                time.sleep(1)

    def _safe_wait(self):
        """Holding a biome alert in safe mode (biome macro on · a biome has not been sent yet)"""
        return bool((self.data.get("biome") or {}).get("enabled")) and bool(self.biome.held) and self.biome.holding()

    # ---------------- AFK 방지 (로블록스 20분 튕김) ----------------
    AFK_EVERY = 300                         # 하던 동작이 끝나고 입력이 없으면 5분마다 점프

    def _afk_idle(self):
        """Velvet is doing nothing in Roblox (mods report their work with busy("afk" tells you)"""
        busy = (self.play.running() or self.ret.running() or self._mod_busy("afk") or self.mpop.running()
                or self.blood.running() or self.fisher.running() or self.items.running() or self.merchant.running() or self.crafter.running()
                or self.matcher.running() or self.mover.running() or self._cal_running() or self.craft_busy
                or self.manual_screen or (self.sell_test_thread and self.sell_test_thread.is_alive())
                or self.ps_busy or time.time() < self.resume_at)
        return not busy

    AFK_GAP = 0.8                           # 컴퓨터를 쓰는 중이면 입력이 이만큼 멈춘 틈에 점프 (치던 글자가 로블록스로 안 들어가게)
    AFK_GAP_WAIT = 20.0                     # 틈을 이만큼 기다려도 안 나면 그냥 점프

    def _afk_loop(self):
        """동작이 끝나고 5분이 지나면 로블록스에서 점프(Space) 한 번 → 다시 5분 … (Velvet 를 켜 둔 동안만)
        컴퓨터를 쓰는 중이어도 점프 · 다른 창을 보고 있었으면 잠깐 로블록스로 갔다가 그 창으로 바로 돌아감
        로블록스를 직접 하고 있으면(로블록스가 맨 앞 + 입력 있음) 튕길 일이 없어서 안 함"""
        while True:
            time.sleep(2.0)
            try:
                if not (self._mod_active() or self.data.get("macro_on")):
                    continue
                now = time.time()
                if not self._afk_idle():
                    self.afk_at = now                # 동작이 끝난 때부터 다시 셈
                    continue
                if now - self.afk_at < self.AFK_EVERY:
                    continue
                hwnd = macro.roblox_window_cached(2.0)
                if not hwnd:
                    continue
                if macro.is_foreground(hwnd) and macro.idle_seconds() < self.AFK_EVERY:
                    self.afk_at = now                # 로블록스를 직접 하는 중
                    continue
                end = now + self.AFK_GAP_WAIT        # 키보드 · 마우스 입력이 잠깐 멈춘 틈을 기다림
                while macro.idle_seconds() < self.AFK_GAP and time.time() < end:
                    time.sleep(0.05)
                if not self.screen_gate.acquire(blocking=False):
                    continue
                try:
                    if not self._afk_idle():
                        continue
                    back = macro.foreground()
                    macro.focus(hwnd, wait=0.15)
                    if self._afk_idle():                 # 앞으로 가져오는 사이에 다른 동작이 시작됐으면 안 누름
                        macro.key_tap("space", 80)
                        self._on_log("Anti-AFK — jump (every 5 minutes · prevents the 20 minute kick)", "d")
                        time.sleep(0.1)
                        macro.focus_back(back)
                    self.afk_at = time.time()
                finally:
                    self.screen_gate.release()
            except Exception as e:
                write_crash(f"afk loop: {e}")
                time.sleep(5)

    # ---------------- 관리 (SolRich 에서 가져온 기능: 로블록스 로그 정리 · 램 정리) ----------------
    def _roblox_logs(self):
        r"""Deletes Roblox log files older than a day from %LOCALAPPDATA%\Roblox\logs — they pile up to several GB"""
        base = Path(os.environ.get("LOCALAPPDATA", "")) / "Roblox" / "logs"
        if not base.is_dir():
            return {"deleted": 0, "failed": 0, "remaining": 0}
        cut = time.time() - 24 * 3600
        deleted = failed = remaining = 0
        for entry in base.iterdir():
            try:
                if not entry.is_file():
                    continue
                if entry.stat().st_mtime > cut:
                    remaining += 1
                    continue
                entry.unlink()
                deleted += 1
            except OSError:
                failed += 1
        return {"deleted": deleted, "failed": failed, "remaining": remaining}

    def _trim_ram(self):
        """Trims the Roblox and Velvet working sets to give memory back (EmptyWorkingSet)"""
        if os.name != "nt":
            return 0
        import ctypes
        k32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
        n = 0
        for pid in procs.pids("RobloxPlayerBeta.exe", "Velvet.exe"):
            h = k32.OpenProcess(0x1F0FFF, False, int(pid))      # PROCESS_ALL_ACCESS
            if not h:
                continue
            try:
                n += 1 if psapi.EmptyWorkingSet(h) else 0
            except OSError:
                pass
            finally:
                k32.CloseHandle(h)
        return n

    def _upkeep_loop(self):
        """Every minute: checks the maintenance items that are on (only while the macro runs)"""
        while True:
            time.sleep(60)
            try:
                if not self.data.get("macro_on"):
                    continue
                if self.data.get("ram_trim") and time.time() - self._trim_at >= \
                        max(5, int(self.data.get("ram_trim_min") or 30)) * 60:
                    self._trim_at = time.time()
                    n = self._trim_ram()
                    if n:
                        self._on_log(f"RAM trim: trimmed {n} process(es)", "d")
                if self.data.get("roblox_logs") and time.time() - self._rlog_at >= 3600:
                    self._rlog_at = time.time()
                    r = self._roblox_logs()
                    if r["deleted"]:
                        self._on_log(f"Cleaned {r['deleted']} old Roblox log file(s)", "d")
            except Exception as e:
                write_crash(f"upkeep loop: {e}")

    def api_rbxclean(self, _):
        r = self._roblox_logs()
        self._on_log(f"Cleaned {r['deleted']} old Roblox log file(s)"
                     + (f" · {r['failed']} failed" if r["failed"] else ""), "g" if r["deleted"] else "n")
        return r

    def api_set_icon(self, p):
        """주/야 테마 전환: 창 · 작업 표시줄 아이콘을 같이 바꿈 (밤 = 보라 아이콘)"""
        ico = Path(__file__).resolve().parent / ("icon-night.ico" if p.get("night") else "icon.ico")
        try:
            import winicon
            winicon.set_current(str(ico))
        except Exception:
            write_crash(traceback.format_exc())
        return {}

    def _macro_user_stop(self):
        """F7: turns the macro button off (stops auto fishing and every Macro tab feature)"""
        with self.lock:
            if self.start_reset is not None:
                self.start_reset.set()
                self.start_reset = None
            self.data["macro_on"] = False
        self._save()
        self._on_log("F7 — macro off", "y")

    def _on_biome_change(self, prev, found, held, fresh=False):
        """매크로 탭 · 레어 바이옴 자동 팝핑: 지금 켜져 있는 로블록스에서 레어 바이옴이 시작되면 포션 사용
        모드 일 · 복귀 · Play 클릭이 도는 중이면 안 함 (held: 안전 모드로 웹후크를 붙잡는 중 — 모드에 그대로 넘김)
        fresh & prev 없음: 앱을 켠 직후 읽은 기존 기록 — 감지 횟수에는 세지 않음"""
        # 통계 탭 · 바이옴 감지 횟수: 바이옴이 바뀔 때마다 이번 실행 + 올타임에 셈
        if found and not (fresh and prev is None):
            with self.lock:
                self.biome_seen[found] = self.biome_seen.get(found, 0) + 1
                st = self.data.get("stats")
                if not isinstance(st, dict):
                    st = self.data["stats"] = {}
                st["biome_all"] = int(st.get("biome_all", 0) or 0) + 1
                bk = "biome_" + str(found)
                st[bk] = int(st.get(bk, 0) or 0) + 1
                self.stat_dirty = self.stat_dirty or time.time()
        self.hooks.emit("biome", prev, found, held)
        mp = self.data.get("mpop", {})
        if not self.data.get("macro_on") or not mp.get("enabled") or found not in popping.POP_BIOMES:
            return
        if self.ret.running() or self.play.running() or self._mod_busy("mpop"):
            self._on_log(f"{found} detected — another feature is running, so no popping on the own server", "y")
            return
        if not (mp.get("biomes_on") or {}).get(found, True):
            self._on_log(f"{found} detected — popping is off for that biome in the Macro tab", "y")
            return
        if not macro.roblox_window_cached(1.0):
            return                          # 옛 로그 파일 (로블록스가 꺼져 있음)
        if self.mpop.running() or self.mpop_wait:
            self._on_log(f"{found} detected — rare biome popping is already running", "d")
            return
        self._urgent_start(found, "mpop")

    SCREEN_NAMES = {"items": "Item use", "merchant": "Merchant buy", "craft": "Potion crafting", "match": "Memory match",
                    "move": "Moving", "cal": "Auto calibration", "blood": "Blood Rain", "ps": "Server check"}

    def _screen_users(self, kind="mpop"):
        """지금 화면(마우스 · 키보드)을 쓰는 기능 [(이름, 멈추는 함수)] — 자동 낚시 · 낚시 중 이동 · 판매는 긴급 기능이 직접 비켜 달라고 함
        kind: 누가 묻는지 — 레어 바이옴 팝핑(mpop)이면 돌고 있는 블러드 레인도 멈춤"""
        out = [(name, f.stop) for name, f in (("items", self.items), ("merchant", self.merchant),
                                               ("craft", self.crafter), ("match", self.matcher))
               if (f.buying() if f is self.merchant else f.running())]
        if kind == "mpop" and self.blood.running():
            out.append(("blood", self.blood.stop))
        if self.mover.thread is not None and self.mover.thread.is_alive():
            out.append(("move", self.mover.stop))
        if self.manual_screen or (self.sell_test_thread and self.sell_test_thread.is_alive()):
            out.append(("move", lambda: None))
        if self.ps_busy:                        # 서버 체크 (메뉴를 열고 닫는 몇 초) — 멈출 수 없어서 끝날 때까지 기다림
            out.append(("ps", lambda: None))
        for flag, ev in self.CALS:
            if getattr(self, flag, False) and getattr(self, ev, None) is not None:
                out.append(("cal", getattr(self, ev).set))
        return out

    def _urgent_cancel(self, found, kind):
        """While waiting, checks if there is no longer a reason to start (macro · feature turned off · Blood Rain: rare biome popping goes first · the biome changed)"""
        if not (self.data.get("macro_on") and (self.data.get("mpop" if kind == "mpop" else "mblood") or {}).get("enabled")):
            return True
        return kind == "blood" and (self.mpop.running() or self.mpop_wait or self.biome.current != found)

    def _urgent_start(self, found, kind):
        """긴급 기능 시작 (kind: mpop = 레어 바이옴 자동 팝핑 / blood = 블러드 레인 자동 생성)
        화면을 쓰는 기능(아이템 사용 · 상인 구매 · 제작 · 메모리 매치 · 이동 · 자동 보정)은 멈추고 끝난 뒤 시작 (같이 클릭하면 꼬임)
        기다림 표시를 먼저 걸어서 그 사이 매크로 루프가 다른 기능을 새로 시작하지 않게"""
        runner = self.mpop if kind == "mpop" else self.blood
        setattr(self, kind + "_wait", True)
        with self.urgent_lock:
            if self._urgent_cancel(found, kind):
                setattr(self, kind + "_wait", False)
                return
            if not self._screen_users(kind):
                try:
                    runner.start(found)
                finally:
                    setattr(self, kind + "_wait", False)
                return
        # 멈추는 기능이 자동 낚시가 비켜주길 기다리는 중일 수 있음 → 이 기능 이름으로 급하게 비켜 달라고 미리 걸어 둠 (던진 낚시 취소)
        self.fisher.hold(0, cancel=True, who=kind)
        threading.Thread(target=self._urgent_after_stop, args=(found, kind), daemon=True).start()

    def _urgent_after_stop(self, found, kind):
        """화면을 쓰던 기능을 멈추고, 전부 멈춘 게 확인되면 시작 (100초 안에 안 멈추면 이번엔 취소)
        메모리 매치 광고는 보상을 위해 끝까지 보고 멈추므로 넉넉하게"""
        runner = self.mpop if kind == "mpop" else self.blood
        started = False
        try:
            names, end = [], time.time() + 100
            while True:
                with self.urgent_lock:
                    if self._urgent_cancel(found, kind):
                        return
                    busy = self._screen_users(kind)
                    if not busy:
                        started = runner.start(found)
                        return
                for name, stop in busy:
                    if name not in names:
                        names.append(name)
                        what = self.SCREEN_NAMES.get(name, name)
                        if name == "ps":
                            self._on_log(f"{found if kind == 'mpop' else biome.show_name(found)} detected — starts after the server check", "y")
                            continue
                        self._on_log(f"{found} detected — stopping {what} and popping first" if kind == "mpop"
                                     else f"{biome.show_name(found)} detected — stopping {what} and doing Blood Rain first", "y")
                    stop()
                if time.time() > end:
                    left = ", ".join(self.SCREEN_NAMES.get(n, n) for n, _ in busy)
                    self._on_log(f"{found} popping cancelled — {left} did not stop" if kind == "mpop"
                                 else f"Auto Blood Rain cancelled — {left} did not stop", "r")
                    return
                time.sleep(0.1)
        except Exception as e:
            write_crash(f"{kind} wait: {e}")
        finally:
            if not started:
                self.fisher.release(kind)          # 미리 걸어 둔 'Step aside' 풀기 (시작됐으면 끝날 때 풂)
            setattr(self, kind + "_wait", False)

    def _blood_due(self):
        """블러드 레인을 만들 차례인 바이옴 기록 (시각, 바이옴) 또는 None
        지금 내 서버 바이옴이 PUMPKIN MOON · GRAVEYARD 이고, 이번 로그 파일에서 확인했고, 이번에 뜬 것을 아직 처리 안 했으면
        (매크로 · 기능을 그 바이옴 중간에 켜도 한 번 함 · 한 번 뜬 바이옴엔 한 번만)"""
        bw = self.biome
        cur, hist = bw.current, bw.history
        if cur not in popping.BLOOD_BIOMES or not hist or bw.seen_file is None or bw.seen_file != bw.file:
            return None
        occ = hist[-1]
        return occ if occ[1] == cur and occ != self.blood_seen else None

    def api_ret_join(self, _):
        """From the main notice while Roblox is closed: joins the own-server link from the macro return settings right away"""
        link = (self.data.get("ret", {}).get("ps_link") or "").strip()
        if not link:
            return {"error": "No own-server link in the return settings"}
        try:
            self.ret_watch = None
            core.open_link(link)
        except Exception as e:
            return {"error": f"Failed to run: {e}"}
        return {"ok": True}

    def api_ret_test(self, _):
        if not self._ret_cfg().get("ps_link"):
            return {"error": "Enter the PS link to return to first"}
        self.hooks.emit("stop")
        self.ret_cause = None
        return {"ok": self.ret.start("Test")} if not self.ret.running() else {"error": "Already returning"}

    def api_play_test(self, _):
        pl = self.data.get("play", {})
        if not pl.get("pos"):
            return {"error": "Pick the Play button position first"}
        if not pl.get("skip_pos"):
            return {"error": "Pick the Click to skip button position first"}
        self.play.start("Test", load_wait=1)
        return {"ok": True}

    def api_play_stop(self, _):
        self.play.stop()
        self.ret.stop()
        self.hooks.emit("stop")
        return {"ok": True}

    # ---------------- 매크로 탭 · 레어 바이옴 자동 팝핑 (내 서버) ----------------
    def api_mpop_default(self, p):
        b = str(p.get("biome", "")).upper()
        if b not in core.POP_TEMPLATES:
            return {"error": "Unknown biome"}
        tpl = json.loads(json.dumps(core.POP_TEMPLATES[b]))
        with self.lock:
            self.data.setdefault("mpop", {}).setdefault("templates", {})[b] = tpl
        self._save()
        return {"template": self.data["mpop"]["templates"][b]}

    def api_mpop_test(self, p):
        b = str(p.get("biome", "")).upper()
        miss = popping.Popper.missing(self._mpop_cfg())
        if miss:
            return {"error": "Shared positions needed: " + ", ".join(miss)}
        if not [i for i in ((self.data.get("mpop", {}).get("templates") or {}).get(b) or {}).get("items", [])
                if i.get("name")]:
            return {"error": "The potion list is empty"}
        self.mpop.start(b, test=True)
        return {"ok": True}

    # 매크로 기준 위치 설정 — 버튼 위치 · 영역 (feat: base = 여러 기능이 같이 쓰는 기준 위치 / mfish = 자동 낚시만)
    MPOS_POINTS = {"base": dict(popping.POS_KEYS, chat_pos="Chat button", collection_pos="Index button", collection_close="Index Exit", dialog_pos="Dialog",
                                menu_pos="Menu button"),
                   "mfish": dict(fishing.POS_KEYS, **dict(sell.SELL_KEYS)),
                   "mmerch": dict(merchant.POS_KEYS), "mcraft": dict(crafter.POS_KEYS), "mmatch": dict(memmatch.POS_KEYS)}
    MPOS_REGIONS = {"base": ("ocr_region", "notice_region"), "mfish": ("panel_region", "reel_region", "result_region", "bar_region"),
                    "mmerch": ("chat_region", "item_region"), "mcraft": ("list_region",), "mmatch": ("note_region",)}
    BANNER_PROGRESS = Path(tempfile.gettempdir()) / f"velvet_banner_{os.getpid()}.txt"

    def _banner_progress(self, to, sec=0.3):
        """Banner gauge: fills from the current value to to (0–1) over sec seconds"""
        try:
            tmp = self.BANNER_PROGRESS.with_suffix(".tmp")
            tmp.write_text(f"{min(1.0, max(0.0, to)):.4f} {max(0.0, sec):.2f}", encoding="utf-8")
            os.replace(tmp, self.BANNER_PROGRESS)
        except OSError:
            pass

    def _banner_proc(self, kind):
        """화면 위 가운데 'do not touch' 안내 띠 (별도 프로세스 · 회색 → 파란 게이지) → Popen 또는 None
        길 기록 띠는 끝을 알 수 없어서 다 찬 상태로 · 매크로 작동 띠는 게이지 없이 (앱이 꺼지면 같이 닫힘)"""
        env = dict(os.environ, VELVET_LANG="en")
        if kind == "macro":
            args = ["--banner", kind, "--parent", str(os.getpid())]
        else:
            self._banner_progress(1.0 if kind in ("measure", "record") else 0.0, 0)
            args = ["--banner", kind, "--progress", str(self.BANNER_PROGRESS)]
        cmd = [sys.executable, *args] if getattr(sys, "frozen", False) else \
            [sys.executable, str(Path(__file__).resolve().parent / "macro.py"), *args]
        try:
            return subprocess.Popen(cmd, creationflags=NO_WINDOW, env=env)
        except Exception:
            return None

    STATUS_FILE = Path(tempfile.gettempdir()) / f"velvet_status_{os.getpid()}.json"
    STATUS_ORDER = (("mpop", "Rare biome auto popping"), ("mblood", "Auto Blood Rain"), ("mitem", "Item use"),
                    ("mmerch", "Merchant auto buy"), ("mcraft", "Auto potion crafting"), ("mmatch", "Memory match"), ("mfish", "Auto fishing"))
    SAFE_NOTE = "[ Safe mode ] is active. Press [ K ] to skip the 1 minute timer."

    def _status_rows(self):
        """The centered lines on screen: the current action (+ the safe-mode notice while holding a biome alert)"""
        rows = []
        if self.data.get("macro_on"):
            snaps = {"mpop": self.mpop.snapshot(), "mblood": self.blood.snapshot(), "mitem": self.items.snapshot(),
                     "mmerch": self.merchant.snapshot(), "mcraft": self.crafter.snapshot(), "mmatch": self.matcher.snapshot(),
                     "mfish": self.fisher.snapshot()}
            on = [k for k, _ in self.STATUS_ORDER if (self.data.get(k) or {}).get("enabled")]
            run = next((k for k, _ in self.STATUS_ORDER if snaps[k].get("running") and (k != "mmerch" or snaps[k].get("job") == "buy")), None)
            mv = self.mover.snapshot()
            if run:
                act = snaps[run].get("msg") or "Running"
            elif mv.get("running"):
                act = mv.get("msg") or "Moving"
            else:
                act = "Idle" if on else "No features on"
            rows.append(["act", "act", str(act)[:80]])
        if self._safe_wait():
            rows.append(["note", "", self.SAFE_NOTE])
        return rows

    def _write_status(self):
        try:
            tmp = self.STATUS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"on": True, "rows": self._status_rows()}, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.STATUS_FILE)
        except Exception:
            pass

    def _status_proc(self):
        env = dict(os.environ, VELVET_LANG="en")
        args = ["--status", str(self.STATUS_FILE), "--parent", str(os.getpid())]
        cmd = [sys.executable, *args] if getattr(sys, "frozen", False) else \
            [sys.executable, str(Path(__file__).resolve().parent / "macro.py"), *args]
        try:
            return subprocess.Popen(cmd, creationflags=NO_WINDOW, env=env)
        except Exception:
            return None

    def _move_banner(self, kind):
        """Switches the move banner (kind: 'move' · 'record' · None = off)"""
        old = getattr(self, "_mv_banner", None)
        if old is not None and old.poll() is None:
            old.kill()
        self._mv_banner = self._banner_proc(kind) if kind else None

    def api_mfish_autocal(self, _):
        """자동 보정 (전부 자동): 화면 위에 'do not touch' 띠를 띄우고
        ① 대기 창(Fish 버튼) 테두리 → ② Fish 를 직접 눌러 입질 → 미니게임 창 테두리 → ③ (릴링은 안 함) 결과창 테두리 → X
        를 차례로 재서 위치를 전부 맞춘 뒤 띠를 끄고 Velvet 화면으로 돌아옴 · F7 이나 버튼을 한 번 더 누르면 취소
        자동 낚시가 돌고 있으면 잠깐 멈췄다가 끝나면 이어감"""
        if getattr(self, "_autocal_running", False):
            self._autocal_stop.set()                 # 진행 중에 다시 누르면 취소
            return {"error": "Cancelling calibration"}
        hwnd = macro.roblox_window_cached(1.0)
        if not hwnd:
            return {"error": "No Roblox window"}
        self._autocal_running, self._autocal_stop = True, threading.Event()
        back = macro.foreground()
        banner = None
        try:
            if not self.fisher.hold(45, who="cal"):             # 자동 낚시 중이면 안전한 곳(Fish 버튼)에서 잠깐 멈춤
                return {"error": "Auto fishing did not stop — turn fishing off and try again"}
            banner = self._banner_proc("autocal")
            result = self._autocal_run(hwnd)
        except (_AutocalStop, fishing.Stopped) as e:
            result = {"error": str(e) or "Calibration cancelled"}
        except Exception as e:
            result = {"error": f"Calibration failed: {e}"}
        finally:
            if banner and banner.poll() is None:
                banner.kill()
            self.fisher.release("cal")
            if not self.fisher.running():
                self.fisher._set(msg="Idle")
            self._autocal_running = False
            macro.focus_back(back)                   # 끝나면 Velvet 화면으로
        if result.get("error") and self.data.get("mfish"):
            self._save()                             # 멈추기 전까지 잰 위치는 저장
            result["mfish"] = self.data["mfish"]
            self._on_log(result["error"], "y")
        return result

    def _autocal_run(self, hwnd):
        import numpy as np
        import mss

        def check():
            if self._autocal_stop.is_set() or macro.key_down_now("f7"):
                raise _AutocalStop("Calibration cancelled")

        def wait(sec):
            end = time.time() + sec
            while time.time() < end:
                check()
                time.sleep(0.05)

        def shot():
            rect = macro.client_rect(hwnd)
            if not rect:
                raise _AutocalStop("No Roblox window")
            with mss.mss() as m:
                g = m.grab({"left": rect[0], "top": rect[1], "width": rect[2], "height": rect[3]})
            return rect, np.frombuffer(g.rgb, np.uint8).reshape(g.height, g.width, 3).astype(np.int16)

        def click(pos):
            rect = macro.client_rect(hwnd)
            macro.focus(hwnd)
            x, y = macro.to_screen(pos[0], pos[1], rect)
            macro.click(x, y)

        def frame_of(rgb, key):
            W, H = rgb.shape[1], rgb.shape[0]
            lo, hi = fishing.WINDOW_SHAPES[key]
            for (x1, y1, x2, y2) in fishing.find_frames(rgb):
                if lo <= (x2 - x1) / max(1, y2 - y1) <= hi:
                    return [round(x1 / W, 4), round(y1 / H, 4), round(x2 / W, 4), round(y2 / H, 4)]
            return None

        def settled(key, sec):
            """The size differs while the window is animating open (rising · shrinking) — only used when the spot matches on two consecutive screens"""
            prev, end = None, time.time() + sec
            while time.time() < end:
                check()
                cur = frame_of(shot()[1], key)
                if cur and prev and all(abs(p - q) <= 0.002 for p, q in zip(cur, prev)):
                    return cur
                prev = cur
                time.sleep(0.1)
            return None

        def apply(key, region):
            with self.lock:
                c = self.data.setdefault("mfish", {})
                c[key] = region
                c.update(fishing.layout_from(region, fishing.WINDOW_KEYS[key]))

        macro.focus(hwnd, wait=0.4)
        done = []
        prog = self._banner_progress
        prog(0.15, 1.0)
        # ① 대기 창 (Fish 버튼이 보여야 함)
        rect, rgb = shot()
        panel = frame_of(rgb, "panel_region")
        if not panel:
            raise _AutocalStop("Could not find the fishing window — press it when the Fish button is visible at your fishing spot")
        apply("panel_region", panel)
        x1, y1, x2, y2 = panel                       # 미니게임 창은 우선 대기 창으로 계산 (아래에서 실제로 재면 바뀜)
        c0, half = (x1 + x2) / 2, (x2 - x1) / 2 * fishing.REEL_FROM_PANEL
        apply("reel_region", [round(c0 - half, 4), y1, round(c0 + half, 4), y2])
        done.append("Waiting window")
        prog(0.2, 0.3)
        mf = self.data["mfish"]
        # ② Fish 를 눌러 입질 → 미니게임 창
        with macro.ScreenGrabber() as sct:
            def biting():
                rect = macro.client_rect(hwnd)
                return self.fisher._bar_seen(sct, rect, mf) or self.fisher._diamond_moved(sct, rect, mf)

            def cast():                              # Fish → Exit 로 바뀜 (또는 그새 입질이 옴)
                end = time.time() + fishing.CAST_WAIT
                while time.time() < end:
                    check()
                    if fishing.button_state(self.fisher._grab_box(sct, macro.client_rect(hwnd), mf["fish_btn"])) == "exit" \
                            or biting():
                        return True
                    time.sleep(0.1)
                return False
            for _ in range(3):                       # 최대 3번 눌러 봄
                check()
                bs = fishing.button_state(self.fisher._grab_box(sct, macro.client_rect(hwnd), mf["fish_btn"]))
                if bs not in ("fish", "exit"):
                    wait(1.0)
                    bs = fishing.button_state(self.fisher._grab_box(sct, macro.client_rect(hwnd), mf["fish_btn"]))
                if bs == "exit" or biting():
                    break                           # 첫 입력도 이미 던진 상태면 Exit 를 누르지 않음
                if bs != "fish":
                    continue
                click(mf["fish_btn"])
                if cast():
                    break
            else:
                raise _AutocalStop("No response from Fish (inventory full?) — only the waiting window was calibrated")
            prog(0.55, 25)                           # 입질은 언제 올지 몰라서 천천히
            end = time.time() + float(mf.get("bite_max", 60)) + 10
            while time.time() < end:                 # 입질 기다림 (미니게임 창이 뜰 때까지)
                check()
                if biting():
                    break
                time.sleep(0.1)
            else:
                click(mf["fish_btn"])                # 던진 걸 거둠 (Exit)
                raise _AutocalStop("No bite, so the minigame window could not be caught — only the waiting window was calibrated")
            prog(0.6, 0.3)
            reel = settled("reel_region", 3.0)       # 미니게임 창
            if reel:
                apply("reel_region", reel)
                done.append("Minigame window")
            else:
                done.append("Minigame window (counted as the waiting window)")
            # ③ 방금 잰 위치로 릴링해서 물고기를 잡음 → 결과창이 뜸
            cfg = dict(fishing.DEFAULTS, **self.data["mfish"])
            prog(0.85, 12)
            self.fisher._reel(sct, macro.client_rect(hwnd), cfg, self._autocal_stop)   # 취소 · F7 이면 Stopped
        mf = self.data["mfish"]
        prog(0.9, 0.3)
        result = settled("result_region", 6.0)
        if result:
            apply("result_region", result)
            done.append("Result window")
        mf = self.data["mfish"]
        mf["cal_win"] = True                         # 자동 보정을 한 번이라도 끝냄 (튜토리얼 안내 완료)
        # 결과창 닫기 (Fish 버튼이 다시 보일 때까지 X)
        if mf.get("close_pos"):
            with macro.ScreenGrabber() as sct:
                for _ in range(30):
                    check()
                    if fishing.button_state(self.fisher._grab_box(sct, macro.client_rect(hwnd), mf["fish_btn"])) == "fish":
                        break
                    click(mf["close_pos"])
                    wait(0.2)
        self._save()
        prog(1.0, 0.2)
        text = " · ".join(done)
        self._on_log(f"Calibration complete: {text}", "g")
        return {"mfish": self.data["mfish"], "done": text}

    # ---------------- 이동 (통합 위치 → 이동) ----------------
    def _set_route(self, i, route):
        with self.lock:
            try:
                self.data["move"]["places"][i]["route"] = core._route(route)
            except (KeyError, IndexError, TypeError):
                return
            self.routes_version += 1
        if not self._save():
            self._on_log("Could not save the recorded route to file", "r")

    # ---------------- 판매 (자동 낚시 → 판매) ----------------
    def _on_fish_start(self, stop):
        """자동 낚시 스레드에서 (낚시를 시작할 때마다): 기준 장소 → 낚시 장소로 이동
        낚시 장소가 아직 설정 안 됐거나 이동이 실패하면 알림만 띄우고 지금 자리에서 낚시"""
        m = self.seller.fish_missing()
        if m:
            self._on_log(f"Not moving to the fishing spot — {m} · fishing here", "n")
            return
        try:
            self.seller.go_fish(stop)
        except move.Stopped:
            if not stop.is_set():                  # 자동 낚시가 멈춘 게 아니면 F7 · 멈춤 버튼 → 매크로 끔
                self._macro_user_stop()
            raise fishing.Stopped()
        except Exception as e:
            self._on_log(f"Could not move to the fishing spot: {e} · fishing here", "n")

    def _on_fish_full(self, stop):
        """From the auto fishing thread: inventory full → sell · True on return (fishing continues) / False if not (fishing stops)"""
        m = self.seller.missing()
        if m:
            self._on_log(f"Inventory full — could not sell: {m}", "n")
            return False
        try:
            sold = self.seller.run(stop)
            if sold:
                self.zero_sells = 0
                return True
            # 팔 물고기가 없었음 = 인벤토리가 가득 찬 게 아니라 낚시 자리가 아니었던 것 (Fish 가 반응 없음)
            self.zero_sells += 1
            if self.zero_sells >= 2:
                self._on_log("Went to sell but there was no fish to sell twice in a row — treating it as a fishing spot problem", "y")
                self._block_fish("No fish to sell")
                return False
            self._on_log("Went to sell but there was no fish to sell — re-fixing the fishing spot and continuing", "y")
            return True
        except move.Stopped:
            if not stop.is_set():                  # 자동 낚시가 멈춘 게 아니면 F7 · 멈춤 버튼 → 매크로 끔
                self._macro_user_stop()
            raise fishing.Stopped()
        except Exception as e:
            self._on_log(f"Sell failed: {e}", "n")
            return False

    def api_sell_autocal(self, _):
        """판매 자동 보정: 플레이어가 Captain Flarg 앞에서 E 를 누르면 대화창 → [Sell Fish] → 상점을 글자(OCR)로 찾아
        대화창(통합 위치) · Sell Fish · 첫 칸 · Sell All · 확인 Sell · 상점 X 를 맞춤 (실제로 팔지는 않음)
        F7 이나 버튼을 한 번 더 누르면 취소 · 자동 낚시가 돌고 있으면 잠깐 멈췄다가 이어감"""
        if getattr(self, "_sellcal_running", False):
            self._sellcal_stop.set()
            return {"error": "Cancelling sell calibration"}
        if self.mover.running():
            return {"error": "Moving is running"}
        hwnd = macro.roblox_window_cached(1.0)
        if not hwnd:
            return {"error": "No Roblox window"}
        self._sellcal_running, self._sellcal_stop = True, threading.Event()
        stop, back, found, banner = self._sellcal_stop, macro.foreground(), {}, [None]

        def set_banner(kind):
            if banner[0] is not None and banner[0].poll() is None:
                banner[0].kill()
            banner[0] = self._banner_proc(kind) if kind else None

        def wait(sec):
            end = time.time() + sec
            while True:
                if stop.is_set() or macro.key_down_now("f7"):
                    raise _AutocalStop("Sell calibration cancelled")
                if time.time() >= end:
                    return
                time.sleep(0.03)

        def click(pos):
            h = macro.roblox_window_cached(1.0)
            rect = macro.client_rect(h) if h else None
            if not rect:
                raise _AutocalStop("No Roblox window")
            macro.focus(h)
            macro.click(*macro.to_screen(pos[0], pos[1], rect))

        def aspect():
            rect = macro.client_rect(macro.roblox_window_cached(1.0))
            return rect[2] / max(1, rect[3])

        def status(msg):
            self._on_log(f"Sell calibration · {msg}", "c")
            if msg.startswith("Dialog found"):
                set_banner("autocal")               # 이제부턴 매크로가 누름 → 'do not touch'
                self._banner_progress(0.2, 2.0)
            step = {"Opening the shop": (0.5, 4.0), "Checking the confirm window (does not sell)": (0.8, 3.0), "Closing the shop": (0.95, 1.0)}.get(msg)
            if step:
                self._banner_progress(*step)

        try:
            if not self.fisher.hold(45, who="cal"):
                return {"error": "Auto fishing did not stop — turn fishing off and try again"}
            set_banner("sellcal")
            macro.focus(hwnd, wait=0.3)
            notes = sell.autocal(lambda r: macro.ocr_boxes(r), click, wait, aspect, found, status)
            error = None
        except _AutocalStop as e:
            error, notes = str(e), []
        except Exception as e:
            error, notes = f"Sell calibration failed: {e}", []
        finally:
            set_banner(None)
            self.fisher.release("cal")
            self._sellcal_running = False
            macro.focus_back(back)
        if found:                                    # 멈추기 전까지 찾은 위치는 저장
            with self.lock:
                b, mf = self.data.setdefault("base", {}), self.data.setdefault("mfish", {})
                for k, v in found.items():
                    (b if k == "dialog_pos" else mf)[k] = v
            self._save()
        names = dict(self.MPOS_POINTS["base"], **self.MPOS_POINTS["mfish"])
        done = ", ".join(names.get(k, k) for k in found)
        res = {"base": self.data.get("base"), "mfish": self.data.get("mfish"), "found": list(found)}
        if error:
            self._on_log(error + (f" (found: {done})" if done else ""), "n")
            res["error"] = error
        else:
            with self.lock:
                self.data.setdefault("mfish", {})["cal_sell"] = True
            self._save()
            res["mfish"] = self.data.get("mfish")
            self._on_log(f"Sell calibration complete: {done}" + (" · " + " · ".join(notes) if notes else ""), "g")
            res["done"] = done
            res["notes"] = notes
        return res

    def api_mmerch_autocal(self, _):
        """상인 자동 보정: 상인이 와 있을 때 플레이어가 상인 앞에서 E 를 누르면 대화창 연타 → Open → 상점 글자로
        Open · 상점 위치를 전부 맞춤 → 상점 닫기 (사지는 않음) · F7 이나 버튼을 한 번 더 누르면 취소"""
        if getattr(self, "_merchcal_running", False):
            self._merchcal_stop.set()
            return {"error": "Cancelling merchant calibration"}
        if self.mover.running() or self.merchant.running():
            return {"error": "Another action is running"}
        hwnd = macro.roblox_window_cached(1.0)
        if not hwnd:
            return {"error": "No Roblox window"}
        self._merchcal_running, self._merchcal_stop = True, threading.Event()
        stop, back, banner = self._merchcal_stop, macro.foreground(), [None]

        def set_banner(kind):
            if banner[0] is not None and banner[0].poll() is None:
                banner[0].kill()
            banner[0] = self._banner_proc(kind) if kind else None

        def wait(sec):
            end = time.time() + sec
            while True:
                if stop.is_set() or macro.key_down_now("f7"):
                    raise _AutocalStop("Merchant calibration cancelled")
                if time.time() >= end:
                    return
                time.sleep(0.03)

        def rect():
            h = macro.roblox_window_cached(1.0)
            r = macro.client_rect(h) if h else None
            if not r:
                raise _AutocalStop("No Roblox window")
            return r

        def click(pos):
            r = rect()
            macro.focus(macro.roblox_window_cached(1.0))
            macro.click(*macro.to_screen(pos[0], pos[1], r))

        def status(msg):
            self._on_log(f"Merchant calibration · {msg}", "c")
            if msg.startswith("Dialog found"):
                set_banner("autocal")
                self._banner_progress(0.3, 2.0)
            step = {"Opening the shop": (0.7, 3.0), "Closing the shop": (0.95, 1.0)}.get(msg)
            if step:
                self._banner_progress(*step)

        found, error = {}, None
        try:
            if not self.fisher.hold(45, who="cal"):
                return {"error": "Auto fishing did not stop — turn fishing off and try again"}
            set_banner("merchcal")
            macro.focus(hwnd, wait=0.3)
            found = merchant.autocal(lambda r: macro.ocr_boxes(r), click, wait, rect, status,
                                     (self.data.get("base") or {}).get("dialog_pos"))
        except _AutocalStop as e:
            error = str(e)
        except Exception as e:
            error = f"Merchant calibration failed: {e}"
        finally:
            set_banner(None)
            self.fisher.release("cal")
            self._merchcal_running = False
            macro.focus_back(back)
        if found:
            with self.lock:
                self.data.setdefault("mmerch", {}).update(found, **({} if error else {"cal_shop": True}))
            self._save()
        if error:
            self._on_log(error, "n")
            return {"error": error, "mmerch": self.data.get("mmerch")}
        self._on_log("Merchant calibration complete", "g")
        return {"mmerch": self.data.get("mmerch")}

    def api_sell_test(self, _):
        """Sell test: base spot → fish selling spot → sell → fishing spot (auto fishing pauses and resumes)"""
        if self.mover.running():
            return {"error": "Moving is already running"}
        m = self.seller.missing()
        if m:
            return {"error": m}

        def run():
            try:
                if not self.fisher.hold(45, who="cal"):
                    self._on_log("Could not run the sell test because auto fishing did not stop", "n")
                    return
                self.seller.run()
            except move.Stopped:
                self._on_log("Sell stopped", "y")
            except Exception as e:
                self._on_log(f"Sell failed: {e}", "n")
            finally:
                self.fisher.release("cal")
        self.sell_test_thread = threading.Thread(target=run, daemon=True)
        self.sell_test_thread.start()
        return {"ok": True}

    def api_move_base(self, _):
        miss = self.mover.base_missing()
        if miss:
            return {"error": miss}
        if not self.mover.start("base"):
            return {"error": "Moving is already running"}
        return {"ok": True}

    def api_move_base_rev(self, _):
        """To the opposite base spot (potion crafting start) — for testing"""
        miss = self.mover.base_missing()
        if miss:
            return {"error": miss}
        if not self.mover.start("rev"):
            return {"error": "Moving is already running"}
        return {"ok": True}

    def api_move_quest_pick(self, _):
        """Quest board Exit button position — press E in front of the quest board to open it, then click Exit on screen"""
        r = self._pick_overlay("--pick-point")
        if r.get("error"):
            return r
        with self.lock:
            self.data.setdefault("move", {})["quest_exit_pos"] = [round(r["x"], 4), round(r["y"], 4)]
        self._save()
        return {"move": self.data["move"]}

    def api_move_place(self, p):
        i = int(p.get("place", -1))
        miss = self.mover.base_missing() or self.mover.path_missing(i)
        if miss:
            return {"error": miss}
        if not self.mover.start("place", i):
            return {"error": "Moving is already running"}
        return {"ok": True}

    def api_move_record(self, p):
        """Route recording: after going to the base spot (opposite base spot for potion crafting), you walk with WASD · Space → F6 (arrive) saves it"""
        i = int(p.get("place", -1))
        places = self.data.get("move", {}).get("places") or []
        if not 0 <= i < len(places):
            return {"error": "Place not found"}
        miss = self.mover.base_missing()
        if miss:
            return {"error": miss}
        if not self.mover.start("record", i):
            return {"error": "Moving is already running"}
        return {"ok": True}

    def api_move_route_clear(self, p):
        i = int(p.get("place", -1))
        with self.lock:
            places = self.data.get("move", {}).get("places") or []
            if not 0 <= i < len(places):
                return {"error": "Place not found"}
            places[i]["route"] = None
            self.routes_version += 1
        self._save()
        return self.api_move_get({})

    def api_move_get(self, _):
        with self.lock:
            move = self.data.get("move", {})
            return {"move": dict(move, places=[dict(pl) for pl in move.get("places") or []]),
                    "routes_version": self.routes_version}

    def api_move_edit_place(self, p):
        """장소 추가 · 이름 바꾸기 · 삭제 — 화면이 set_config 로 move 를 통째로 고치지 않고
        전용 API 만 바꾼다 (길 기록 중에 목록이 바끼는 사고를 막음)"""
        action, feat = p.get("action"), p.get("feat")
        if feat not in core.MOVE_FEATS or feat in core.MOVE_TEMPLATES:
            return {"error": "Fixed places cannot be changed"}
        with self.lock:
            places = self.data["move"]["places"]
            if self.mover.running() or p.get("routes_version") != self.routes_version:
                return {"error": "Moving or the place changed — try again shortly"}
            if action == "add":
                if len(places) >= 30:
                    return {"error": "You can save up to 30 places"}
                places.append({"name": "", "feat": feat, "key": "", "route": None})
            else:
                i = int(p.get("place", -1))
                if not 0 <= i < len(places) or places[i].get("feat") != feat:
                    return {"error": "Place not found"}
                if action == "rename":
                    places[i]["name"] = str(p.get("name") or "")[:40]
                elif action == "delete":
                    places.pop(i)
                else:
                    return {"error": "Unknown place edit"}
            self.routes_version += 1
        if not self._save():
            return {"error": "Failed to save settings"}
        return self.api_move_get({})

    def api_move_arrive(self, _):
        self.mover.arrive()
        return {"ok": True}

    def api_move_stop(self, _):
        self.mover.stop()
        return {"ok": True}

    def api_mpos_point(self, p):
        feat, key = str(p.get("feat", "")), str(p.get("key", ""))
        if key not in self.MPOS_POINTS.get(feat, {}):
            return {"error": "Unknown item"}
        r = self._pick_overlay("--pick-point")
        if r.get("error"):
            return r
        with self.lock:
            self.data.setdefault(feat, {})[key] = [round(r["x"], 4), round(r["y"], 4)]
        self._save()
        return {"pos": self.data[feat][key]}

    def api_mpos_region(self, p):
        """Region drag — for mfish, the fishing · result window regions also compute the inner positions (Fish button · reeling bar · result X · title) and save them"""
        feat = str(p.get("feat", ""))
        keys = self.MPOS_REGIONS.get(feat, ())
        key = str(p.get("key") or (keys[0] if keys else ""))
        if key not in keys:
            return {"error": "Unknown item"}
        r = self._pick_overlay("--pick-region")
        if r.get("error"):
            return r
        with self.lock:
            c = self.data.setdefault(feat, {})
            c[key] = r["region"]
            if feat == "mfish" and key in fishing.WINDOW_KEYS:
                lay = fishing.layout_from(r["region"], fishing.WINDOW_KEYS[key])
                if key == "panel_region" and c.get("reel_region"):
                    lay.pop("bar_region", None)       # 미니게임 창을 따로 지정했으면 릴링 바는 그쪽 기준 그대로
                c.update(lay)
        self._save()
        return {"region": r["region"], feat: self.data[feat]}

    def api_mpop_ocr_test(self, _):
        region = self.data.get("base", {}).get("ocr_region")
        if not region:
            return {"error": "Pick the OCR area first"}
        back = macro.foreground()
        try:
            text = macro.ocr_region(region, item=True)
        except ModuleNotFoundError:
            return {"error": "OCR package not installed (run from run.bat)"}
        except Exception as e:
            return {"error": f"OCR error: {e}"}
        finally:
            macro.focus_back(back)
        name, count = popping.parse_ocr(text)
        self._on_log(f"OCR test: '{text[:60]}' → name '{name}' · count {count}", "d")
        return {"text": text, "name": name, "count": count, "engine": macro.ocr_engine_name()}

    def api_mfish_check(self, _):
        """State check: reads the Fish button color, reeling bar, and result window title from the current screen and reports"""
        mf = self._mfish_cfg()
        hwnd = macro.roblox_window_cached(1.0)
        if not hwnd:
            return {"error": "No Roblox window"}
        # Velvet 창이 로블록스를 가리면 Velvet 화면을 읽게 됨 → 로블록스를 맨 앞으로 띄우고 확인 후 Velvet 로 돌아옴
        back = macro.foreground()
        macro.focus(hwnd, wait=0.35)
        rect = macro.client_rect(hwnd)
        if not rect:
            return {"error": "No Roblox window"}
        try:
            out = {}
            with macro.ScreenGrabber() as sct:
                if mf.get("fish_btn"):
                    st = fishing.button_state(self.fisher._grab_box(sct, rect, mf["fish_btn"]))
                    out["button"] = {"fish": "Fish (blue)", "exit": "Exit (red)"}.get(st, "Not visible")
                if mf.get("bar_region"):
                    box, top_in, bh = self.fisher._bar_geom(rect, mf["bar_region"])
                    xs = box.pop("_x")
                    img = sct.grab(box)
                    rgb = fishing._np(bytes(img.bgra), img.width, img.height)
                    found = fishing.find_bar_rows(rgb, top_in, bh)
                    if found:
                        top_in, bh, xs = found[0], found[1], (found[2] + 1, found[3])
                    a = fishing.analyze_bar(rgb[:, xs[0]:xs[1]], top_in, bh)
                    out["bar"] = (f"Visible · my position {a['marker']:.0f} · segment {a['zone']}" if a["present"] and a["marker"] is not None
                                  else "Visible" if a["present"] else "Not visible")
                if mf.get("panel_region"):
                    moved = self.fisher._diamond_moved(sct, rect, mf)
                    out["diamond"] = "Minigame seat" if moved else "Waiting seat (not the minigame)"
                if mf.get("notice_region"):
                    text = macro.notice_check(sct, rect, mf["notice_region"], fishing.FULL_WORDS)
                    out["notice"] = "Inventory full notice showing" if text else "None"
                if mf.get("title_pos"):
                    t = fishing.classify_title(self.fisher._grab_box(sct, rect, mf["title_pos"], 0.12, 0.05))
                    out["title"] = {"success": "Success", "junk": "Junk", "fail": "Failed"}.get(t, "Not visible")
            return out
        except Exception as e:
            return {"error": f"Check failed: {e}"}
        finally:
            macro.focus_back(back)

    def api_mfish_stop(self, _):
        self.fisher.stop()
        return {"ok": True}

    def api_mpop_stop(self, _):
        self.mpop.stop()
        return {"ok": True}

    def api_mblood_test(self, _):
        """Auto Blood Rain test: searches Cursed Rune Fragment and only checks the count (does not use it)"""
        miss = popping.Popper.missing(self._mblood_cfg())
        if miss:
            return {"error": "Shared positions needed: " + ", ".join(miss)}
        if self._emergency() or self._single_running():
            return {"error": "Another action is running"}
        self.blood.start(popping.BLOOD_BIOMES[0], test=True)
        return {"ok": True}

    def api_mblood_stop(self, _):
        self.blood.stop()
        return {"ok": True}

    def api_mitem_test(self, _):
        """Auto item use test: uses each enabled item once right now, ignoring cooldowns"""
        miss = popping.Popper.missing(self.items._merged())
        if miss:
            return {"error": "Shared positions needed: " + ", ".join(miss)}
        keys = [k for k, _, _ in popping.ItemUser.ITEMS if (self.data.get("mitem") or {}).get(k)]
        if not keys:
            return {"error": "The item to use is turned off"}
        if self.items.running() or self.mover.running():
            return {"error": "Another action is running"}
        self.items.start(keys, test=True)
        return {"ok": True}

    def _place_of(self, feat, key):
        for i, pl in enumerate((self.data.get("move") or {}).get("places") or []):
            if pl.get("feat") == feat and pl.get("key") == key and (pl.get("route") or {}).get("ev"):
                return i
        return None

    def _craft_notice_bg(self):
        try:
            self._craft_notice()
        except Exception as e:
            write_crash(f"craft notice: {e}")
        finally:
            self.craft_check_at, self.craft_busy = time.time(), False

    def _craft_notice(self):
        """알림 영역에 하늘색 'Auto Crafted' 알림 → 제작 대기에 올림 (같은 포션은 1분 동안 한 번만)
        제작할 포션을 직접 입력해 뒀으면 그 포션 · 비어 있으면 알림 글자(OCR)에서 포션 이름을 읽음"""
        region = (self.data.get("base") or {}).get("notice_region")
        if not region:
            if not self.craft_warned:
                self.craft_warned = True
                self._on_log("Not auto crafting — pick the notice area in Macro settings → Shared positions", "n")
            return
        hwnd = macro.roblox_window_cached(2.0)
        rect = macro.client_rect(hwnd) if hwnd else None
        if not rect:
            return
        with macro.ScreenGrabber() as sct:
            text = macro.notice_check(sct, rect, region, ("crafted", "crofted"), color="blue", min_ratio=0.006)
        if not text:
            return
        typed = crafter.typed_name((self.data.get("mcraft") or {}).get("potion"))
        name = typed or crafter.crafted_name(text)
        if not name:
            if time.time() - getattr(self, "_craft_unread", 0) > 60:
                self._craft_unread = time.time()
                self._on_log("Auto Crafted notice — could not read the potion name · set the potion in Macro settings → Auto potion crafting to craft it", "y")
            return
        if time.time() - self.craft_seen.get(name, 0) > 60:
            now = time.time()
            self.craft_seen = {k: t for k, t in self.craft_seen.items() if now - t < 600}   # 오래된 기록은 버림
            self.craft_seen[name] = now
            self.craft_pending = (name, time.time())
            self._on_log(f"Auto Crafted notice — {name}" + (" (the typed potion)" if typed else ""), "g")

    def api_mcraft_test(self, p):
        """제작 테스트: 지금 바로 그 포션으로 (이동 → F → 검색 → Open Recipe → Add Everything → Craft → Add Everything)
        이름을 안 보내면 매크로 설정 → 포션 자동 제작에 입력한 'Potion to craft'"""
        name = crafter.typed_name(p.get("name") or (self.data.get("mcraft") or {}).get("potion"))
        if not name:
            return {"error": "Enter the potion to craft"}
        if self._place_of("mcraft", "craft_spot") is None:
            return {"error": "First record the 'potion crafting spot' route in Macro settings → Auto potion crafting → Movement"}
        if self.crafter.running() or self.mover.running():
            return {"error": "Another action is running"}
        self.fisher.stop()
        self.crafter.start_job(name, test=True)
        return {"ok": True, "name": name}

    def api_mcraft_autocal(self, _):
        """포션 제작 자동 보정: 플레이어가 Stella 앞에서 F 를 누르면 제작 창 → 목록 첫 칸 → Open Recipe → Add Ingredients 를
        글자로 재서 위치를 저장하고 창을 닫음 (재료는 안 넣음) · F7 이나 버튼을 한 번 더 누르면 취소"""
        if getattr(self, "_craftcal_running", False):
            self._craftcal_stop.set()
            return {"error": "Cancelling potion crafting calibration"}
        if self.mover.running() or self.crafter.running():
            return {"error": "Another action is running"}
        hwnd = macro.roblox_window_cached(1.0)
        if not hwnd:
            return {"error": "No Roblox window"}
        self._craftcal_running, self._craftcal_stop = True, threading.Event()
        stop, back, banner = self._craftcal_stop, macro.foreground(), [None]

        def set_banner(kind):
            if banner[0] is not None and banner[0].poll() is None:
                banner[0].kill()
            banner[0] = self._banner_proc(kind) if kind else None

        def wait(sec):
            end = time.time() + sec
            while True:
                if stop.is_set() or macro.key_down_now("f7"):
                    raise _AutocalStop("Potion crafting calibration cancelled")
                if time.time() >= end:
                    return
                time.sleep(0.03)

        def rect():
            h = macro.roblox_window_cached(1.0)
            r = macro.client_rect(h) if h else None
            if not r:
                raise _AutocalStop("No Roblox window")
            return r

        def click(pos):
            r = rect()
            macro.focus(macro.roblox_window_cached(1.0))
            macro.click(*macro.to_screen(pos[0], pos[1], r))

        def status(msg):
            self._on_log(f"Potion crafting calibration · {msg}", "c")
            if msg.startswith("Craft window found"):
                set_banner("autocal")
                self._banner_progress(0.3, 1.5)
            step = {"Checking Open Recipe (no ingredients added)": (0.75, 3.0), "Closing the window": (0.95, 1.0)}.get(msg)
            if step:
                self._banner_progress(*step)

        found, error = {}, None
        try:
            if not self.fisher.hold(45, who="cal"):
                return {"error": "Auto fishing did not stop — turn fishing off and try again"}
            set_banner("craftcal")
            macro.focus(hwnd, wait=0.3)
            found = crafter.autocal(lambda r: macro.ocr_boxes(r), click, wait, rect, status)
        except _AutocalStop as e:
            error = str(e)
        except Exception as e:
            error = f"Potion crafting calibration failed: {e}"
        finally:
            set_banner(None)
            self.fisher.release("cal")
            self._craftcal_running = False
            macro.focus_back(back)
        if found:
            with self.lock:
                self.data.setdefault("mcraft", {}).update(found, **({} if error else {"cal_shop": True}))
            self._save()
        if error:
            self._on_log(error, "n")
            return {"error": error, "mcraft": self.data.get("mcraft")}
        self._on_log("Potion crafting calibration complete", "g")
        return {"mcraft": self.data.get("mcraft")}

    def api_mmatch_autocal(self, _):
        """메모리 매치 자동 보정: 플레이어가 보드 앞에서 E 를 누르면 알림 창 · Start/Available 버튼 · Watch AD 칸 ·
        카드 판 자리를 글자로 재서 저장하고 창을 닫음 (Start · 광고는 안 누름) · F7 이나 버튼을 한 번 더 누르면 취소"""
        if getattr(self, "_matchcal_running", False):
            self._matchcal_stop.set()
            return {"error": "Cancelling memory match calibration"}
        if self.mover.running() or self.matcher.running():
            return {"error": "Another action is running"}
        hwnd = macro.roblox_window_cached(1.0)
        if not hwnd:
            return {"error": "No Roblox window"}
        self._matchcal_running, self._matchcal_stop = True, threading.Event()
        stop, back, banner = self._matchcal_stop, macro.foreground(), [None]

        def set_banner(kind):
            if banner[0] is not None and banner[0].poll() is None:
                banner[0].kill()
            banner[0] = self._banner_proc(kind) if kind else None

        def wait(sec):
            end = time.time() + sec
            while True:
                if stop.is_set() or macro.key_down_now("f7"):
                    raise _AutocalStop("Memory match calibration cancelled")
                if time.time() >= end:
                    return
                time.sleep(0.03)

        def rect():
            h = macro.roblox_window_cached(1.0)
            r = macro.client_rect(h) if h else None
            if not r:
                raise _AutocalStop("No Roblox window")
            return r

        def click(pos):
            r = rect()
            macro.focus(macro.roblox_window_cached(1.0))
            macro.click(*macro.to_screen(pos[0], pos[1], r))

        def status(msg):
            self._on_log(f"Memory match calibration · {msg}", "c")
            if msg.startswith("Memory match window found"):
                set_banner("autocal")
                self._banner_progress(0.6, 1.5)
            elif msg == "Closing the window":
                self._banner_progress(0.95, 1.0)

        found, notes, error = {}, [], None
        try:
            if not self.fisher.hold(45, who="cal"):
                return {"error": "Auto fishing did not stop — turn fishing off and try again"}
            set_banner("matchcal")
            macro.focus(hwnd, wait=0.3)
            found, notes = memmatch.autocal(lambda r: macro.ocr_boxes(r), click, wait, rect, status)
        except _AutocalStop as e:
            error = str(e)
        except Exception as e:
            error = f"Memory match calibration failed: {e}"
        finally:
            set_banner(None)
            self.fisher.release("cal")
            self._matchcal_running = False
            macro.focus_back(back)
        if found:
            with self.lock:
                self.data.setdefault("mmatch", {}).update(found, **({} if error else {"cal_note": True}))
            self._save()
        if error:
            self._on_log(error, "n")
            return {"error": error, "mmatch": self.data.get("mmatch")}
        self._on_log("Memory match calibration complete" + (" · " + " · ".join(notes) if notes else ""), "g")
        return {"mmatch": self.data.get("mmatch"), "notes": notes}

    def api_mmatch_boardcal(self, _):
        """Card board calibration: while the memory match board is up, measures the 20 cards, chances left, and Close position from text and saves"""
        if self.matcher.running():
            return {"error": "Auto memory match is running — stop it and try again"}
        hwnd = macro.roblox_window_cached(1.0)
        rect = macro.client_rect(hwnd) if hwnd else None
        if not rect:
            return {"error": "No Roblox window"}
        try:
            macro.focus(hwnd, wait=0.3)
            found = memmatch.board_autocal(lambda r: macro.ocr_boxes(r), macro.client_rect(hwnd))
        except Exception as e:
            self._on_log(f"Card board calibration failed: {e}", "n")
            return {"error": f"Card board calibration failed: {e}"}
        with self.lock:
            self.data.setdefault("mmatch", {}).update(found)
        self._save()
        self._on_log("Card board calibration complete", "g")
        return {"mmatch": self.data.get("mmatch")}

    def api_mmatch_test(self, _):
        """Memory match test: at the current spot (in front of the board) E → check → match if possible"""
        if self.matcher.running() or self.mover.running():
            return {"error": "Another action is running"}
        self.fisher.stop()
        self.matcher.start_job(here=True, test=True)
        return {"ok": True}

    def api_mmatch_stop(self, _):
        self.matcher.stop()
        return {"ok": True}

    def api_mcraft_stop(self, _):
        self.crafter.stop()
        self.craft_pending = None
        return {"ok": True}

    def _on_merchant_done(self, job, name):
        if job == "check" and name:
            if (self.data.get("mmerch") or {}).get("buy") and any(
                    k.startswith(name + "_") for k in self.data["mmerch"]["buy"]):
                self.merchant_pending = (name, time.time())
            else:
                self._on_log(f"{name} — nothing to buy, so not going", "d")

    def _on_merchant_cal(self, lay):
        with self.lock:
            self.data.setdefault("mmerch", {}).update(lay)
        self._save()

    def api_mmerch_check(self, _):
        """Chat check test: reads the chat window once now (if the merchant is here, continues to buying)"""
        c = self.data.get("mmerch") or {}
        if not c.get("chat_region"):
            return {"error": "The chat text area must be picked (Macro settings → Merchant auto buy → Chat)"}
        if self.merchant.running():
            return {"error": "Merchant auto buy is running"}
        self.merchant.seen.clear()
        self.merchant.counts = {}            # 테스트: 채팅에 보이는 도착 줄을 전부 새로 온 것으로
        self.merchant.start_job("check")
        return {"ok": True}

    def api_mmerch_buy_test(self, p):
        """Buy test: one full pass from the Merchant Teleporter to the end (while the merchant is here)"""
        name = "Jester" if p.get("name") == "Jester" else "Mari"
        miss = merchant.Merchant.missing(self.data.get("mmerch") or {}, self.data.get("base") or {})
        if miss:
            return {"error": "Position needed: " + ", ".join(miss)}
        if self.merchant.running() or self.mover.running():
            return {"error": "Another action is running"}
        self.fisher.stop()
        self.merchant.start_job("buy", name)
        return {"ok": True}

    def api_mmerch_stop(self, _):
        self.merchant.stop()
        self.merchant_pending = None
        return {"ok": True}

    def api_mitem_stop(self, _):
        self.items.stop()
        return {"ok": True}

    def api_play_pos(self, p):
        """Picks a position with one click on the Roblox screen — which: play (Play button) / skip (Click to skip)"""
        key = "skip_pos" if p.get("which") == "skip" else "pos"
        r = self._pick_overlay("--pick-point")
        if r.get("error"):
            return r
        with self.lock:
            self.data.setdefault("play", {})[key] = [round(r["x"], 4), round(r["y"], 4)]
        self._save()
        return {"pos": self.data["play"][key]}

    # ---------------- 바이옴 매크로 ----------------
    def api_webhook_test(self, _):
        b = self.data.get("biome", {})
        hooks = [h for h in b.get("webhooks", []) if h]
        if not hooks:
            return {"error": "No webhook URL"}
        bad = [h for h in hooks if not biome.is_webhook(h)]
        if bad:
            return {"error": "That is not a Discord webhook URL"}
        res = biome.send_all(hooks, biome.test_payload(b.get("player"), b.get("ps_link")), wait=True)
        ok = sum(1 for _, r in res if r is True)
        return {"ok": ok, "total": len(hooks), "errors": [r for _, r in res if r is not True]}

    def api_pick_point(self, p):
        return macro.pick_point(p.get("key", "f8"), float(p.get("timeout", 30))) or {"error": "Cancelled"}

    def api_pick_region(self, _):
        return self._pick_overlay("--pick-region")

    def _pick_overlay(self, flag):
        """로블록스 화면 위 선택 창 (tkinter 창이라 별도 프로세스로 띄우고 결과는 임시 파일로 받음)
        --pick-region: 드래그로 영역 / --pick-point: 클릭 1번으로 위치 / --pick-file: 프로그램 고르기
        선택 창이 가끔 안 뜨고(로블록스 뒤에 숨는 등) 그대로 2분 넘게 기다리느라 다른 위치 지정도 막히던 문제 →
        창이 실제로 떴는지 신호(.shown 파일)를 받고, 6초 안에 안 뜨면 끄고 한 번 더 띄움 · 그래도 안 되면 바로 실패로 끝냄"""
        for attempt in range(2):
            r = self._pick_once(flag)
            if r.get("error") != "__not_shown__":
                return r
            if attempt == 0:
                self._on_log("The position picker did not show — opening it again", "y")
        return {"error": "The position picker did not open — put Roblox in windowed mode and try again"}

    def _pick_once(self, flag):
        import tempfile
        self.api_pick_cancel(None)                 # 남아 있던 선택 창이 있으면 정리 (안 그러면 계속 막힘)
        out = Path(tempfile.gettempdir()) / f"velvet_pick_{os.getpid()}.json"
        shown = Path(str(out) + ".shown")
        out.unlink(missing_ok=True)
        shown.unlink(missing_ok=True)
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, flag, str(out)]
        else:
            cmd = [sys.executable, str(Path(__file__).resolve().parent / "macro.py"), flag, str(out)]
        env = dict(os.environ, VELVET_LANG="en")   # 안내 글자 언어
        limit = 300 if flag in ("--pick-file", "--pick-mod") else 150
        self.fisher.no_focus = True             # 선택 창이 떠 있는 동안 자동 낚시가 로블록스를 앞으로 끌어오지 않게
        try:
            proc = subprocess.Popen(cmd, creationflags=NO_WINDOW, env=env)
            self._pick_proc = proc
            start = time.time()
            while proc.poll() is None:
                waited = time.time() - start
                # 프로그램 고르기 창은 윈도우 기본 창이라 신호를 안 보냄 → 시간만 봄
                if flag not in ("--pick-file", "--pick-mod") and waited > 6 and not shown.exists():
                    proc.kill()
                    return {"error": "__not_shown__"}
                if waited > limit:
                    proc.kill()
                    return {"error": "Timed out"}
                time.sleep(0.1)
            if getattr(self, "_pick_cancelled", False):
                return {"error": "Cancelled"}
            if not out.exists():
                return {"error": "Selection failed"}
            return json.loads(out.read_text(encoding="utf-8"))
        except Exception as e:
            return {"error": str(e)}
        finally:
            self._pick_proc, self._pick_cancelled = None, False
            self.fisher.no_focus = False
            out.unlink(missing_ok=True)
            shown.unlink(missing_ok=True)

    def api_pick_cancel(self, _):
        """Closes the floating (or hidden-behind) picker window — pressing the same button again cancels"""
        proc = getattr(self, "_pick_proc", None)
        if proc and proc.poll() is None:
            self._pick_cancelled = True
            try:
                proc.kill()
            except Exception:
                pass
        return {"ok": True}

    def api_ocr_test(self, p):
        region = p.get("region")
        if not region or len(region) != 4:
            return {"error": "No region selected"}
        try:
            text = macro.ocr_region(region)
            core.log(f"OCR test: {text[:60] or '(nothing read)'}", "d")
            return {"text": text}
        except ModuleNotFoundError as e:
            core.log(f"OCR package missing: {e}", "r")
            return {"error": "OCR package not installed (run from run.bat)"}
        except Exception as e:
            core.log(f"OCR error: {type(e).__name__}: {e}", "r")
            return {"error": f"OCR error: {e}"}

    # 로블록스 꺼짐 감시 (앱이 켜지면 바로)
    def start_watch(self):
        if not getattr(self, "_crash_thread", None):
            self._crash_thread = threading.Thread(target=self._crash_watch, daemon=True)
            self._crash_thread.start()

    # ---------------- 모드 · 플러그인 (mods.py) ----------------
    def api_mods_list(self, _):
        return {"mods": modmod.listing(self), "folder": str(modmod.MOD_DIR)}

    def api_mods_toggle(self, p):
        mid = str(p.get("id") or "")
        if mid not in {m.id for m in self.mods}:
            return {"error": "Uninstalled mod"}
        with self.lock:
            self.data.setdefault("mods", {})[mid] = {"enabled": bool(p.get("on"))}
        self._save()
        return {"mods": modmod.listing(self), "restart": True}

    def api_mods_install(self, p):
        """Pick a mod file → install (uses the given path) · applies after restart"""
        path = str(p.get("path") or "")
        if not path:
            r = self._pick_overlay("--pick-mod")
            if r.get("error") == "Cancelled":
                return {"cancel": True}
            if r.get("error"):
                return r
            path = r.get("path") or ""
            if not path:
                return {"cancel": True}
        try:
            info = modmod.install(path)
        except Exception as e:
            return {"error": f"Could not install: {e}"}
        return self._mod_installed(info)

    def _mod_installed(self, info):
        """Enables installed mods and puts them in the list (applies after restart)"""
        with self.lock:
            self.data.setdefault("mods", {})[info["id"]] = {"enabled": True}
        self._save()
        name = info.get("name") or info["id"]
        self._on_log(f"Mod installed: {name} V{info.get('version') or '?'} — applies after restarting Velvet", "g")
        self.mods = [m for m in self.mods if m.id != info["id"]] + [m for m in modmod.scan() if m.id == info["id"]]
        return {"ok": True, "name": name, "restart": True, "mods": modmod.listing(self)}

    def api_mods_remove(self, p):
        mid = str(p.get("id") or "")
        try:
            modmod.remove(mid)
        except Exception as e:
            return {"error": str(e)}
        with self.lock:
            (self.data.get("mods") or {}).pop(mid, None)
        self._save()
        self.mods = [m for m in self.mods if m.id != mid]
        self._on_log(f"Mod removed: {mid} — applies after restarting Velvet", "y")
        return {"ok": True, "restart": True, "mods": modmod.listing(self)}

    def api_mods_folder(self, _):
        modmod.MOD_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(modmod.MOD_DIR))
        return {"ok": True}

    # ---------------- 창 조작 (테두리 없는 창 — 화면이 직접 부름) ----------------
    def _win_hwnd(self):
        try:
            import winicon
            ws = winicon.find_windows()
            return ws[0] if ws else None
        except Exception:
            return None

    def api_win_drag(self, _):
        """When the top bar is pressed → starts the window move loop (follows the cursor)"""
        import velvetwin
        h = self._win_hwnd()
        return {"ok": bool(h and velvetwin.drag(h))}

    def api_win_close(self, _):
        import velvetwin
        h = self._win_hwnd()
        if h:
            velvetwin.close(h)
        return {"ok": True}

    def api_restart(self, _):
        """Restart Velvet (mods on · off · install apply) — launches a new one and closes this one"""
        exe = Path(sys.executable)
        cmd = [str(exe)] if exe.name.lower().startswith("velvethost") else [str(exe), str(Path(__file__).resolve())]
        try:
            subprocess.Popen(cmd, cwd=str(Path(__file__).resolve().parent), creationflags=NO_WINDOW, close_fds=True)
        except Exception as e:
            return {"error": f"Could not turn it back on: {e}"}

        def bye():
            time.sleep(0.4)
            shutdown()
            p = getattr(self, "edge_proc", None)
            if p and p.poll() is None:
                subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
            os._exit(0)
        threading.Thread(target=bye, daemon=True).start()
        return {"ok": True}

    # 크레딧 링크 (정해진 주소만 열기)
    WEB_LINKS = {
        "discord": "https://discord.gg/8euVmstUe",
        "roblox": "https://www.roblox.com/games/15532962292/Sols-RNG-Biomes",
        "donate": "",
        "web": "",
    }

    def api_open_web(self, p):
        url = self.WEB_LINKS.get(str(p.get("site", "")))
        if not url:
            return {"error": "Getting ready"}
        import webbrowser
        webbrowser.open(url)
        return {"ok": True}

    def api_uninstall(self, _):
        """Velvet 완전 삭제: 창을 닫고 %LOCALAPPDATA%\\VelvetMacro (앱·런타임·설정·기록·화면 프로필) 를 통째로 지움.
        실행기(Velvet.exe)는 그대로 — 다시 켜면 처음부터 새로 설치됨.
        이 프로그램(런타임)도 그 폴더 안에 있어서 직접은 못 지움 → 꺼진 뒤에 지우는 cmd 를 따로 띄움"""
        root = Path(os.environ.get("VELVET_ROOT") or (Path(os.environ.get("LOCALAPPDATA", "")) / APP_NAME))
        if root.name.lower() != APP_NAME.lower() or not os.environ.get("LOCALAPPDATA"):
            return {"error": "Could not find the folder to delete"}
        self._on_log("Delete Velvet completely — closes the window and deletes the data", "r")
        # 프로그램·화면이 완전히 꺼질 때까지 1초마다 최대 30번 다시 시도하는 배치 파일 (끝나면 자기 자신도 지움)
        # 경로는 %LOCALAPPDATA% 로 써서 사용자 이름에 한글이 있어도 문제없게
        bat = Path(os.environ.get("TEMP") or os.environ.get("TMP") or str(Path.home())) / f"velvet_uninstall_{os.getpid()}.cmd"
        target = r"%LOCALAPPDATA%\VelvetMacro"
        bat.write_text("\r\n".join([
            "@echo off",
            "for /l %%i in (1,1,30) do (",
            "  ping -n 2 127.0.0.1 >nul",
            f'  rmdir /s /q "{target}" 2>nul',
            f'  if not exist "{target}" goto done',
            ")",
            ":done",
            'del "%~f0"',
        ]) + "\r\n", encoding="ascii")
        try:
            subprocess.Popen(["cmd", "/d", "/c", str(bat)], creationflags=NO_WINDOW, close_fds=True,
                             cwd=str(bat.parent))
        except Exception as e:
            return {"error": f"Failed to run: {e}"}

        def bye():
            time.sleep(0.6)                       # 화면이 응답을 받을 시간
            shutdown()
            p = getattr(self, "edge_proc", None)
            if p and p.poll() is None:
                subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
            os._exit(0)
        threading.Thread(target=bye, daemon=True).start()
        return {"ok": True}

    # 업데이트 로그 — GitHub 릴리스 설명(RELEASE_NOTES.md 로 올라간 것)을 그대로 가져옴 · 10분 동안은 다시 안 받음
    RELEASES_API = "https://api.github.com/repos/rngenesis0-coder/Velvet-app/releases?per_page=100"
    _changelog_cache = (0.0, None)

    @staticmethod
    def _split_notes(body):
        """Release notes → {"ko": Korean part, "en": English part} (by ## … Update headings)"""
        parts, cur = {"ko": [], "en": []}, None
        for line in (body or "").replace("\r\n", "\n").split("\n"):
            h = re.match(r"\s*## .*?(업데이트|Update)\s*$", line)
            if h:
                cur = "ko" if h.group(1) == "Update" else "en"
            elif cur:
                parts[cur].append(line)
        return {k: "\n".join(v).strip() for k, v in parts.items()}

    def api_changelog(self, p):
        at, cached = self._changelog_cache
        if cached is not None and not p.get("refresh") and time.time() - at < 600:
            return cached
        try:
            import urllib.request
            req = urllib.request.Request(self.RELEASES_API, headers={
                "User-Agent": "VelvetMacro", "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                rel = json.loads(r.read().decode("utf-8"))
        except Exception as e:
            return {"error": f"Could not load the update log: {e}"}
        entries = []
        for x in rel:
            if x.get("draft") or not str(x.get("tag_name", "")).startswith("v"):
                continue
            notes = self._split_notes(x.get("body"))
            if not notes["ko"] and not notes["en"]:
                continue                                    # 설명이 없는 릴리스는 안 보여줌
            entries.append({"version": x["tag_name"][1:], "date": str(x.get("published_at") or "")[:10], **notes})
        entries.sort(key=lambda e: [int(n) if n.isdigit() else 0 for n in e["version"].split(".")], reverse=True)
        out = {"entries": entries, "current": VERSION}
        Bridge._changelog_cache = (time.time(), out)
        return out

    def api_ocr_info(self, _):
        """Velvet settings · OCR detection: the engine in use · whether RapidOCR is installed"""
        rapid = macro.rapid_available()
        return {"engine": macro.ocr_engine_name(), "rapid": rapid, "mode": macro.OCR_MODE["mode"],
                "rapid_error": None if rapid else macro._OCR.failed}

    def api_open_folder(self, _):
        os.startfile(str(core.DATA_BASE))      # 설정·로그가 있는 폴더
        return {"ok": True}


BRIDGE = None

MIME = {".gif": "image/gif", ".png": "image/png", ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
        ".ico": "image/x-icon", ".woff2": "font/woff2"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self):
        # DNS 리바인딩 차단: 주소창 이름이 127.0.0.1 / localhost 일 때만
        return (self.headers.get("Host") or "").split(":")[0] in ("127.0.0.1", "localhost")

    def _origin_ok(self):
        # 다른 사이트에서 보낸 요청 차단 (화면은 같은 주소에서만 보냄)
        o = self.headers.get("Origin")
        port = self.server.server_address[1]
        return o is None or o in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        path = self.path.split("?")[0].split("#")[0]
        if path == "/":
            path = "/index.html"
        if path.startswith("/mods/"):            # 모드 화면 파일 (mods.py)
            got = modmod.serve(path)
            return self._send(200, got[0], got[1]) if got else self._send(404, {"error": "not found"})
        f = (WEB_DIR / path.lstrip("/")).resolve()
        if WEB_DIR.resolve() not in f.parents or not f.is_file():
            return self._send(404, {"error": "not found"})
        self._send(200, f.read_bytes(), MIME.get(f.suffix, "application/octet-stream"))

    def do_POST(self):
        token = (self.headers.get("X-Token") or "").encode("utf-8", "ignore")
        if not self._host_ok() or not self._origin_ok() or not secrets.compare_digest(token, TOKEN.encode()):
            return self._send(403, {"error": "forbidden"})
        name = self.path.split("?")[0].removeprefix("/api/")
        fn = getattr(BRIDGE, "api_" + name, None) if re.fullmatch(r"[a-z_]{1,40}", name) else None
        if not fn:
            return self._send(404, {"error": "unknown api"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n < 0 or n > MAX_BODY:
                return self._send(413, {"error": "too large"})
            payload = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if not isinstance(payload, dict):
                return self._send(400, {"error": "bad request"})
            result = BRIDGE.screen_request(fn, payload) if name in BRIDGE.SCREEN_REQUESTS else fn(payload)
            self._send(200, result or {})
        except Exception as e:
            write_crash(traceback.format_exc())
            self._send(500, {"error": str(e)})


# ---------------------------------------------------------------- Edge 앱 창
def _forget_edge_window(profile_dir):
    """Drop the window placement Edge saved for the app window.

    Edge reopens app windows at the size they were closed at. If a run ever
    ended with a messed-up size it would come back that way forever, so just
    clear the note before launching — --window-size then decides, as usual.
    """
    import json
    try:
        p = Path(profile_dir) / "Default" / "Preferences"
        if not p.is_file():
            return
        d = json.loads(p.read_text(encoding="utf-8"))
        b = d.get("browser")
        if isinstance(b, dict) and "app_window_placement" in b:
            b.pop("app_window_placement")
            p.write_text(json.dumps(d), encoding="utf-8")
    except Exception:
        pass


def find_edge():
    cands = []
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        if base:
            cands.append(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    try:
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(root, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe") as k:
                    cands.insert(0, Path(winreg.QueryValue(k, None)))
            except OSError:
                pass
    except ImportError:
        pass
    return next((c for c in cands if c.is_file()), None)


def _clean_install_leftovers():
    """For launcher installs: cleans old folders that could not be deleted because files were locked during an update (runtime.old etc.) · half-downloaded zips"""
    if not os.environ.get("VELVET_DATA"):
        return
    import shutil
    root = Path(os.environ["VELVET_DATA"]).parent
    for name in ("runtime.old", "runtime.new", "app.old", "app.new"):
        shutil.rmtree(root / name, ignore_errors=True)
    for z in root.glob("tmp*.zip"):
        try:
            if time.time() - z.stat().st_mtime > 3600:
                z.unlink()
        except OSError:
            pass


def _kill_stale_velvet():
    """이미 돌고 있는 Velvet 을 정리 — 인스턴스가 두 개면 로블록스 입력 · 로그 읽기를 서로 겹쳐서
    (화면은 예전 인스턴스의 토큰으로 403 → 누르는 게 아무것도 안 되는 것처럼 보임) 새로 켜는 쪽이 이기고 예전 것은 끈다"""
    try:
        procs.kill(("Velvet.exe",), wait=3.0)     # 자기 자신은 빼고 끔
    except Exception:
        pass


def _ps_edge(ps):
    """Velvet 프로필 msedge 를 대상으로 하는 PowerShell 한 줄 (느린 첫 조회에도 끊기지 않게 넉넉한 타임아웃)"""
    import subprocess
    NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                          creationflags=NO_WINDOW, timeout=40, capture_output=True)


def _stale_edge_ps(profile_dir):
    marker = str(profile_dir).lower()
    return ("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
            "Where-Object { $_.CommandLine -and $_.CommandLine.ToLower().Contains('" +
            marker.replace("'", "") + "') } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")


def _stale_edge_count(profile_dir):
    marker = str(profile_dir).lower()
    ps = ("(Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
          "Where-Object { $_.CommandLine -and $_.CommandLine.ToLower().Contains('" +
          marker.replace("'", "") + "') } | Measure-Object).Count")
    try:
        return int((_ps_edge(ps).stdout or b"0").decode().strip() or 0)
    except Exception:
        return -1


def _kill_stale_edge(profile_dir, tries=3):
    """이전 실행이 남긴 (같은 프로필을 쓰는) msedge 를 정리 — Edge 는 프로세스 하나가 이미 살아 있으면
    --app 를 줘도 그 창에 탭으로 열어 버려서, 예전 토큰 화면에 갇혀 모든 버튼이 403 처럼 보임.
    첫 CIM 조회가 느려서 타임아웃으로 못 죽이는 경우가 있어, 확실히 0 개가 될 때까지 확인 · 재시도한다."""
    for _ in range(tries):
        try:
            _ps_edge(_stale_edge_ps(profile_dir))
        except Exception:
            continue
        n = _stale_edge_count(profile_dir)
        if n <= 0:
            return
        time.sleep(0.5)


def _edge_has_port(port):
    """이 실행의 포트가 적힌 --app 을 가진 msedge 가 살아 있는지 (새 창이 예전 브라우저 프로세스에 흡수됐는지 판별용)"""
    marker = str(DATA_DIR / "ui").lower()
    ps = ("(Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | Where-Object { "
          "$_.CommandLine -and $_.CommandLine.ToLower().Contains('" + marker + "') -and "
          "$_.CommandLine.ToLower().Contains('" + f"127.0.0.1:{port}" + "') } | Measure-Object).Count")
    try:
        return int((_ps_edge(ps).stdout or b"0").decode().strip() or 0) > 0
    except Exception:
        return True                          # 못 확인하면 그냥 둔다 (기존 동작)


def main():
    global BRIDGE
    _kill_stale_velvet()                  # 두 개가 동시에 돌면 입력 · 감지가 서로 부딪힌다
    BRIDGE = Bridge()
    modmod.load_all(BRIDGE)               # 모드 · 플러그인 (데이터 폴더 → mods)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/#{TOKEN}"

    threading.Thread(target=_clean_install_leftovers, daemon=True).start()
    BRIDGE.start_watch()                  # 로블록스 꺼짐 감시
    # OCR 엔진은 미리 불러두지 않음 — 글자를 읽어야 할 때만 따로 띄우고, 안 쓰면 꺼짐 (메모리 절약)
    BRIDGE._on_log(f"OCR engine: {macro.ocr_engine_name()}", "d")
    BRIDGE.hooks.emit("ready")

    edge = find_edge()
    proc = None
    if edge:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _forget_edge_window(DATA_DIR / "ui")   # 마지막 창 크기를 Edge 가 기억하는데, 이상하게 작아졌으면 그대로 돌아오니 지워 줌
        _kill_stale_edge(DATA_DIR / "ui")      # 이전 실행이 남긴 Edge 가 살아 있으면 --app 가 일반 창으로 열려서 흰 테두리 · 탭줄이 보임
        # 화면은 이 PC 안의 페이지 하나뿐 → 업데이트 확인 · 동기화 · 미리 띄워 두는 여분 프로세스 등 쓸데없는 일은 끔 (메모리 절약)
        proc = subprocess.Popen([str(edge), f"--app={url}", f"--user-data-dir={DATA_DIR / 'ui'}",
                                 f"--window-size={WIN_W},{WIN_H}", "--no-first-run", "--no-default-browser-check",
                                 "--force-dark-mode",                      # Edge 158+ draws its own app titlebar in --app — force it dark so no white edges
                                 "--disable-features=Translate,msEdgeSidebarV2,SpareRendererForSitePerProcess,"
                                 "msEdgeShoppingUI,msShoppingExp,msEdgeCollections,msUndersideButton,msWebAssist,"
                                 "msEdgeEnhanceImages,EdgeWorkspaces,OptimizationHints,OptimizationGuideModelDownloading,"
                                 "MediaRouter,DialMediaRouteProvider,AutofillServerCommunication,BackForwardCache",
                                 "--renderer-process-limit=1", "--disk-cache-size=1048576", "--disable-gpu-shader-disk-cache",
                                 "--disable-extensions", "--disable-background-networking", "--disable-component-update",
                                 "--disable-sync", "--disable-default-apps", "--no-pings", "--disable-breakpad",
                                 "--disable-domain-reliability", "--js-flags=--optimize-for-size"])
        # 띄운 창이 정말 이 실행의 것인지 확인 — 예전 실행의 Edge 가 살아 있으면 새 --app 이 그 창에 탭으로 붙어서
        # 예전 토큰 화면에 갇힌다 (모든 버튼이 조용히 실패하는 '완전히 망가진' 상태의 원인). 남아 있으면 다시 죽이고 한 번 더 띄움.
        time.sleep(2.0)
        if _stale_edge_count(DATA_DIR / "ui") > 0 and not _edge_has_port(port):
            _kill_stale_edge(DATA_DIR / "ui")
            time.sleep(0.5)
            try:
                proc.kill()
            except Exception:
                pass
            proc = subprocess.Popen([str(edge), f"--app={url}", f"--user-data-dir={DATA_DIR / 'ui'}",
                                     f"--window-size={WIN_W},{WIN_H}", "--no-first-run", "--no-default-browser-check",
                                     "--force-dark-mode", "--disable-features=Translate,msEdgeSidebarV2",
                                     "--disable-extensions", "--disable-background-networking"])
    else:
        import webbrowser
        webbrowser.open(url)
    BRIDGE.edge_proc = proc
    try:                                  # 제목 표시줄 통째로 제거 + 크기 잠금 (화면의 ✕ · 드래그 띠가 대신)
        import velvetwin
        velvetwin.watch(alive=lambda: not core.STOP.is_set(), fit=(WIN_W, WIN_H))
    except Exception:
        pass
    try:                                  # 창 · 작업 표시줄 아이콘을 Velvet 아이콘으로
        import winicon
        # 크기 · 위치 · 오프닝 애니메이션은 velvetwin.watch 가 맡는다 (여기서 fit 을 넘기면
        # 두 감시 루프가 크기를 두고 싸워서 오프닝이 끊긴다)
        if BRIDGE.data.get("win_size") != f"{WIN_W}x{WIN_H}":
            BRIDGE.data["win_size"] = f"{WIN_W}x{WIN_H}"
            BRIDGE._save()
        winicon.keep(str(Path(__file__).resolve().parent / "icon.ico"), alive=lambda: not core.STOP.is_set())
    except Exception as e:
        write_crash(f"window icon: {e}")

    # 창이 닫히면 종료: Edge 프로세스가 끝났고, 화면에서 오는 신호도 끊겼을 때
    started = time.time()
    while True:
        time.sleep(1)
        alive = proc is not None and proc.poll() is None
        silent = time.time() - (BRIDGE.last_ping or started) > (8 if BRIDGE.last_ping else 60)
        if not alive and silent:
            break

    shutdown(server)


_SHUT = threading.Lock()


def shutdown(server=None):
    """On close: notifies mods (so they clean up their work) → saves stats"""
    if not _SHUT.acquire(blocking=False):
        return
    core.STOP.set()
    try:
        if BRIDGE:
            BRIDGE.hooks.emit("shutdown")
    except Exception:
        pass
    try:
        macro._OCR.close()                    # OCR 일꾼도 끔
    except Exception:
        pass
    try:
        if BRIDGE:
            BRIDGE.save_stats()               # 통계 (올타임) 마지막 몫
    except Exception:
        pass
    if server:
        server.shutdown()


if __name__ == "__main__":
    if "--ocr-worker" in sys.argv:           # OCR 일꾼 (본체가 자기 자신을 다시 띄울 때)
        _here = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
        import runpy
        sys.exit(runpy.run_path(str(_here / "ocr_proc.py"), run_name="__main__") or 0)
    if "--pick-region" in sys.argv:          # exe 로 묶었을 때 영역 지정 창으로 다시 실행되는 경우
        macro.pick_region_to_file(sys.argv[sys.argv.index("--pick-region") + 1])
        sys.exit(0)
    if "--pick-file" in sys.argv:            # 프로그램 고르기 창
        macro.pick_file_to_file(sys.argv[sys.argv.index("--pick-file") + 1])
        sys.exit(0)
    if "--pick-mod" in sys.argv:             # 모드 파일 고르기 창
        macro.pick_file_to_file(sys.argv[sys.argv.index("--pick-mod") + 1], "mod")
        sys.exit(0)
    if "--pick-point" in sys.argv:           # 클릭 위치 지정 창
        macro.pick_region_to_file(sys.argv[sys.argv.index("--pick-point") + 1], "point")
        sys.exit(0)
    if "--status" in sys.argv:               # 매크로 작동 중 오른쪽 가운데 상태 창
        _pp = sys.argv[sys.argv.index("--parent") + 1] if "--parent" in sys.argv else None
        macro.show_status(sys.argv[sys.argv.index("--status") + 1], parent=_pp)
        sys.exit(0)
    if "--banner" in sys.argv:               # 화면 위 안내 띠 (자동 보정 중 · 이동 중)
        _i = sys.argv.index("--banner")
        _p = sys.argv[sys.argv.index("--progress") + 1] if "--progress" in sys.argv else None
        _pp = sys.argv[sys.argv.index("--parent") + 1] if "--parent" in sys.argv else None
        macro.show_banner(sys.argv[_i + 1] if len(sys.argv) > _i + 1 else "autocal", progress=_p, parent=_pp,
                          seconds=86400 if _pp else 240)
        sys.exit(0)
    try:
        main()
    except Exception:
        write_crash(traceback.format_exc())
        try:
            shutdown()
        except Exception:
            pass
        raise
