# -*- coding: utf-8 -*-
"""
물고기 판매 — 자동 낚시 중 인벤토리가 가득 차면 (Fish 를 3번 눌러도 반응 없음 · Cannot Fish 알림)
  기준 장소 → 물고기 판매 장소(Captain Flarg) 로 이동 → 카메라 정렬(채팅 · 도감) → E → 대화창 눌러 넘기기 → [Sell Fish]
  → (첫 칸 → Sell All → 확인 Sell) 을 확인창이 안 뜰 때까지 반복 (최대 sell_max 번)
  → X 로 상점 닫기 → 기준 장소 → 낚시 장소 로 돌아감
다 팔았는지: Sell All 을 눌렀는데 확인창(초록 Sell 버튼)이 안 뜸 → 물고기가 없음 (버튼 자리 픽셀만 봄)
이동은 move.Mover 를 그대로 씀 (기준 장소 · 장소별 기록한 길)
대화창 위치는 여러 기능이 같이 쓰는 통합 위치(base.dialog_pos) — get_cfg 가 같이 넘겨 줌
"""
import contextlib
import re
import threading

import macro

SELL_KEYS = (("sell_fish_pos", "Sell Fish button"), ("first_fish_pos", "First fish cell"),
             ("sell_all_pos", "Sell All button"), ("confirm_sell_pos", "Confirm Sell button"), ("shop_close_pos", "Shop close X"))


CONFIRM_GREEN = 0.04                                         # 확인창 Sell 버튼 자리의 밝은 초록 비율 (떠 있으면 약 10~35% · 없으면 0%)


class Seller:
    def __init__(self, mover, get_cfg, get_move, log):
        self.mover = mover                  # move.Mover (기준 장소 · 장소 이동)
        self.get_cfg = get_cfg              # 자동 낚시 설정 (판매 위치 + 통합 위치의 대화창)
        self.get_move = get_move            # 이동 설정 (장소 목록)
        self.log = log
        self.lock = threading.Lock()

    def _place_index(self, key):
        for i, pl in enumerate((self.get_move() or {}).get("places") or []):
            if pl.get("feat") == "mfish" and pl.get("key") == key:
                return i
        return None

    def _path_missing(self, keys):
        m = self.mover.base_missing()
        if m:
            return m
        for key in keys:
            i = self._place_index(key)
            if i is None:
                return "Place not found"
            m = self.mover.path_missing(i)
            if m:
                return m
        return None

    def missing(self):
        """Why selling cannot run (empty settings) → message or None"""
        cfg = self.get_cfg() or {}
        if not cfg.get("dialog_pos"):
            return "The dialog position must be picked (Macro settings → Shared positions → Dialog)"
        miss = [n for k, n in SELL_KEYS if not cfg.get(k)]
        if miss:
            return f"Sell positions needed: {', '.join(miss)} (Macro settings → Auto fishing → Selling)"
        return self._path_missing(("sell_spot", "fish_spot"))

    def fish_missing(self):
        """Why the fishing spot cannot be reached → message or None"""
        return self._path_missing(("fish_spot",))

    def _green(self, pos):
        """The bright green (button text · border) ratio 0–1 in a small cell at the confirm Sell button · None if not visible"""
        try:
            import numpy as np
            hwnd = macro.roblox_window_cached(1.0)
            rect = macro.client_rect(hwnd) if hwnd else None
            if not rect:
                return None
            x, y = macro.to_screen(pos[0], pos[1], rect)
            w, h = max(8, int(rect[3] * 0.08)), max(6, int(rect[3] * 0.04))     # 버튼 글자 'Sell' 정도 크기
            data, gw, gh = macro.grab((x - w // 2, y - h // 2, w, h))
            px = np.frombuffer(data, np.uint8).reshape(gh, gw, 4).astype(np.int16)
            b, g, r = px[..., 0], px[..., 1], px[..., 2]
            return float(((g > 120) & (g > r + 30) & (g > b + 30)).mean())   # 화면 밝기 · 색감이 달라도 잡히게 넉넉히
        except Exception:
            return None

    def _wait_confirm(self, pos, before, timeout, mv):
        """Sell All 뒤 확인창(Sell · Cancel)이 떴는지 → 누를 Sell 위치 (안 뜨면 None = 물고기 없음)
        ① 지정한 Sell 자리의 초록 픽셀 (빠름) ② 글자 Sell · Cancel (0.5초마다 · 자리가 달라도 찾음) 둘 중 하나라도 보이면 뜬 것
        (예전엔 초록 픽셀만 0.8초 봐서, 확인창이 늦게 뜨거나 색 · 자리가 조금 다르면 'No fish' 으로 보고 상점을 닫았음)"""
        import time
        end, ocr_at = time.time() + timeout, time.time() + 0.3
        while True:
            g = self._green(pos)
            if g is not None and g >= CONFIRM_GREEN and g >= (before or 0) + 0.03:
                return pos
            if time.time() >= ocr_at:
                ocr_at = time.time() + 0.5
                try:
                    conf = find_confirm(macro.ocr_boxes(None))
                except Exception:
                    conf = None
                if conf:
                    return conf[0]
            if time.time() >= end:
                return None
            mv._wait(0.05)

    def _confirm_open(self, pos, before):
        """Whether the confirm window is still up (Sell pressed but not closed) — by green pixels · text"""
        g = self._green(pos)
        if g is not None and g >= CONFIRM_GREEN and g >= (before or 0) + 0.03:
            return True
        try:
            return bool(find_confirm(macro.ocr_boxes(None)))
        except Exception:
            return False

    @staticmethod
    def _press(mv, pos):
        """Game button press — moves nearby before pressing so Roblox registers the mouse (pressing instantly sometimes gets swallowed)"""
        rect = mv._rect()
        x, y = macro.to_screen(pos[0], pos[1], rect)
        macro.move_to(x + 3, y + 3)
        mv._wait(0.05)
        macro.click(x, y)

    @contextlib.contextmanager
    def _borrow(self, stop):
        """Borrows the mover in this thread (the on-screen banner · state) — stop: a stop signal watched together (stops when auto fishing turns off)"""
        mv = self.mover
        if mv.running():
            raise RuntimeError("Moving is already running")
        with self.lock:
            mv.stop_ev = threading.Event()
            if stop is not None:
                def relay(ev=mv.stop_ev):
                    while not ev.is_set():
                        if stop.wait(0.2):
                            ev.set()
                threading.Thread(target=relay, daemon=True).start()
            mv._banner("move")
            mv._set(ext=True, error=None)
            try:
                yield mv
            finally:
                mv._release_keys()
                mv._banner(None)
                mv._set(msg="Idle", ext=False)
                mv.stop_ev.set()                 # relay 스레드 정리

    def go_fish(self, stop=None):
        """When auto fishing starts: base spot → fishing spot (move.Stopped if stopped)"""
        m = self.fish_missing()
        if m:
            raise RuntimeError(m)
        fish_i = self._place_index("fish_spot")
        with self._borrow(stop) as mv:
            mv.plan(mv.base_time() + mv.place_time(fish_i))
            self.log("Moving to the fishing spot", "c")
            mv._set(msg="Going to the fishing spot")
            mv.go_base()
            mv.walk(fish_i)
            self.log("Arrived at the fishing spot", "g")

    def run(self, stop=None):
        """판매 한 번 (이 스레드에서 끝까지) — stop: 같이 볼 멈춤 신호 (자동 낚시가 꺼지면 같이 멈춤)
        멈추면 move.Stopped"""
        m = self.missing()
        if m:
            raise RuntimeError(m)
        cfg = self.get_cfg() or {}
        sell_i, fish_i = self._place_index("sell_spot"), self._place_index("fish_spot")
        with self._borrow(stop) as mv:
            d = float(cfg.get("sell_delay", 0))          # 클릭마다 더 기다릴 시간 (렉이 있으면 늘림)
            pre = 2.8 + 2.5 + 1.0 + 2 * d                # 카메라 정렬 · E · 대화 넘기기 · Sell Fish
            per = 2.5 + 3 * d + 0.05                      # 물고기 한 종류 파는 데 (클릭 3번)
            post = 0.5 + d                                # 상점 닫기
            sell_part = pre + 6 * per + post              # (6종류로 어림 · 더 많으면 게이지가 잠깐 기다림)
            mv.plan(2 * mv.base_time() + mv.place_time(sell_i) + mv.place_time(fish_i) + sell_part)
            self.log("Going to sell fish", "c")
            mv._set(msg="Selling · going to the fish selling spot")
            mv.go_base()
            mv.walk(sell_i)
            mv._set(msg="Selling · camera align (chat · index)")
            acc0 = mv._acc
            mv._advance(pre)
            mv.align_camera()                    # E 를 누르기 전에 화면부터 맞춤
            mv._set(msg="Selling · dialog")
            macro.key_tap("e")
            mv._wait(0.2)
            # 선택지 [Sell Fish] 가 보일 때까지 대화 넘기기 (누를 때마다 확인) → 보이면 그 글자를 누름 (못 찾으면 지정한 위치)
            sf = skip_dialog(lambda: mv._click(cfg["dialog_pos"]), macro.ocr_boxes, ("sellfish",), mv._wait)
            mv._wait(0.15 + d)
            mv._click([sf[1], sf[2]] if sf else cfg["sell_fish_pos"])
            mv._wait(1.0 + d)
            sold, warned = 0, False
            for _ in range(int(cfg.get("sell_max", 100))):
                mv._set(msg=f"Selling · selling ({sold} kinds)")
                if mv._acc + per <= acc0 + pre + 6 * per + 0.01:   # 어림한 것보다 많으면 게이지는 거기서 기다림
                    mv._advance(per)
                # 시간: 첫 칸 0.5초 → Sell All → 확인 1.5초 (목록이 당겨질 때까지)
                # 다 팔았는지: Sell All 뒤에 확인창(초록 Sell 버튼)이 안 뜨면 물고기가 없는 것 — 버튼 자리 작은 칸의 픽셀만 봄
                mv._click(cfg["first_fish_pos"])
                mv._wait(0.5 + d)
                before = self._green(cfg["confirm_sell_pos"])
                self._press(mv, cfg["sell_all_pos"])
                sell_pos = self._wait_confirm(cfg["confirm_sell_pos"], before, 2.5 + d, mv)
                if not sell_pos:                              # Sell All 을 눌러도 확인창이 없음 = 팔 물고기가 없음
                    break
                if sell_pos != cfg["confirm_sell_pos"] and not warned:
                    warned = True
                    self.log("The confirm Sell button is not where it was picked, so it was found by text and pressed — redo the sell calibration", "y")
                mv._wait(0.15 + d)
                # Sell → 확인창이 닫힐 때까지 (안 닫히면 다시 · 최대 3번)
                for _try in range(3):
                    self._press(mv, sell_pos)
                    mv._wait(1.2 + d)
                    if not self._confirm_open(sell_pos, before):
                        break
                else:
                    self.log("The confirm window did not close after pressing Sell — check the sell positions", "y")
                    break
                mv._wait(0.3 + d)
                sold += 1
            self.log(f"Fish selling done ({sold} kinds)", "g")
            mv._acc = acc0 + pre + 6 * per
            mv._advance(post)
            mv._click(cfg["shop_close_pos"])
            mv._wait(0.5 + d)
            mv._set(msg="Selling · going back to the fishing spot")
            mv.go_base()
            mv.walk(fish_i)
            self.log("Arrived at the fishing spot — fishing continues", "g")
            return sold


# ---------------------------------------------------------------- 판매 자동 보정
# 플레이어가 Captain Flarg 앞에서 E 를 직접 누르면: 대화창 → [Sell Fish] → Fishing Shop 을 글자(OCR)로 찾아 위치를 전부 맞춤
# 상점은 창 크기에 따라 모양이 바뀜 (작은 창 = 좁고 긴 상점) → 비율 대신 상점 안 글자들을 기준으로 계산
#   Buy · Sell 탭 = 오른쪽 목록의 왼쪽 · 오른쪽 끝 / 목록의 물고기 이름 = 칸 (이름은 칸 아래쪽)
#   'Fishing Shop' 제목 = 왼쪽 끝 · X 줄 / Sell All = 왼쪽 정보 아래


def _norm(text):
    """English only · lowercase · letters the game font confuses collapse into one (a ↔ o · i ↔ l: 'Concel', 'Sell AlI')"""
    return re.sub(r"[^a-z]", "", str(text).lower()).replace("a", "o").replace("i", "l")


def find_text(boxes, *keys, exact=False):
    """OCR 덩어리 [(글자, x, y, w, h)] 중 key 가 들어간 첫 덩어리
    exact: 그 글자로 시작하는 짧은 덩어리만 ('Sell All' 이 확인창 문장 '...sell all of' 에 걸리지 않게)
    덩어리에 다른 글자가 같이 붙어 읽혔으면 (뒤에 깔린 'Player will ... rejoin' 등) key 부분의 가운데로 옮김"""
    ks = [_norm(k) for k in keys]
    for b in boxes:
        n = _norm(b[0])
        for k in ks:
            if (n.startswith(k) and len(n) <= len(k) + 2) if exact else k in n:
                return _sub_box(b, k) if len(n) > len(k) + 2 else b
    return None


def _sub_box(b, k):
    """The horizontal position of the key part inside the chunk (estimated by character ratio)"""
    text = str(b[0])
    idx = [i for i, ch in enumerate(text) if "a" <= ch.lower() <= "z"]     # 영문 글자의 원래 자리
    n = _norm(text)
    i = n.find(k)
    if i < 0 or not idx or len(text) < 2:
        return b
    a, z = idx[i], idx[i + len(k) - 1] + 1
    left = b[1] - b[3] / 2
    return (text[a:z], left + b[3] * (a + z) / 2 / len(text), b[2], b[3] * (z - a) / len(text), b[4])


def _r(x, y):
    return [round(min(1.0, max(0.0, x)), 4), round(min(1.0, max(0.0, y)), 4)]


def dialog_point(boxes):
    """대화창 가운데 — NPC 대화창은 화면 가운데에 뜸 · 세로는 이름 줄 ~ 대사 줄 (~ Click to skip) 사이
    (작은 창에선 'Click to skip.' 글자가 너무 작아서 못 읽음 → 대사 줄 'Arrrr…' 로 찾음)"""
    line = find_text(boxes, "orrr", "whotdoyou")
    skip = find_text(boxes, "clicktoskip", "toskip")
    ref = line or skip
    if not ref:
        return None
    names = [b for b in boxes if "coptolnflorg" in _norm(b[0]) and b[2] < ref[2]]
    ys = [ref[2]] + ([max(names, key=lambda b: b[2])[2]] if names else []) + ([skip[2]] if skip and line else [])
    return _r(0.5, sum(ys) / len(ys))


def shop_layout(boxes, title, sell_all, aspect):
    """Shop text → positions inside the shop (aspect = window width / height) · RuntimeError if it cannot measure"""
    buy = next((b for b in boxes if _norm(b[0]) == "buy" and b[2] > title[2]), None)
    tab = next((b for b in boxes if _norm(b[0]) == "sell" and buy and abs(b[2] - buy[2]) < 0.03 and b[1] > buy[1]), None)
    if not (buy and tab):
        raise RuntimeError("Could not find the shop Buy · Sell tabs")
    half = (tab[1] - buy[1]) / 2
    left, right = buy[1] - half, tab[1] + half                   # 오른쪽 목록의 왼쪽 · 오른쪽 끝
    span = sell_all[2] - title[2]                                # 제목 → Sell All 세로 거리
    out = {"shop_close_pos": _r(right - 0.85 * title[4] / aspect, title[2])}
    # 첫 칸: 목록 안 물고기 이름 중 맨 위 줄 · 맨 왼쪽 열 (이름은 칸 아래쪽 → 줄 간격의 30% 위가 칸 가운데)
    names = sorted((b for b in boxes if left < b[1] < right and buy[2] + 0.02 < b[2] < sell_all[2] + 0.05
                    and len(_norm(b[0])) >= 3), key=lambda b: b[2])
    if names:
        top = names[0][2]
        rows = sorted({round(b[2], 2) for b in names})
        pitch = next((y - top for y in rows if y - top > names[0][4] * 1.5), None)
        if pitch is None:                                        # 한 줄뿐 → 칸 가로 간격으로
            xs = sorted(b[1] for b in names if abs(b[2] - top) < names[0][4])
            pitch = (xs[1] - xs[0]) * aspect if len(xs) > 1 else names[0][4] * 3
        col = min(b[1] for b in names)
        out["first_fish_pos"] = _r(col, top - 0.3 * pitch)
    else:                                                        # 물고기가 없음 → 목록 왼쪽 위에서 어림
        w = (right - left) / 5
        out["first_fish_pos"] = _r(left + w * 0.55, buy[2] + w * aspect * 0.8)
    x1 = title[1] - title[3] / 2 - 0.005                         # 상점 왼쪽 끝
    # 확인창 Sell (확인창이 안 떴을 때만 씀): 상점 가운데에서 조금 왼쪽
    out["confirm_sell_pos"] = _r((x1 + right) / 2 - 0.155 * (right - x1), title[2] + 0.66 * span)
    return out


def find_confirm(boxes):
    """The green Sell · red Cancel of the confirm window (Sell Confirm) → (sell position, cancel position) or None"""
    cancel = find_text(boxes, "cancel", exact=True)
    if not cancel:
        return None
    sells = [b for b in boxes if _norm(b[0]) == "sell" and abs(b[2] - cancel[2]) < 0.04 and b[1] < cancel[1]]
    if not sells:
        return None
    s = max(sells, key=lambda b: b[1])                       # Cancel 바로 왼쪽 (왼쪽 정보 아래 Sell 버튼 말고)
    return [round(s[1], 4), round(s[2], 4)], [round(cancel[1], 4), round(cancel[2], 4)]


DIALOG_AREA = [0.0, 0.4, 1.0, 1.0]                           # 대화창 · 선택지가 뜨는 곳 (화면 아래쪽)
SKIP_GAP = 0.1                                               # 대화 넘기기 연타 간격 (초)


SKIP_SETTLE = 0.35                                           # 대화창을 누른 뒤 다음 대사 · 선택지가 뜰 때까지 (초)


def skip_dialog(click, ocr, keys, wait, timeout=12.0, exact=False, pick=None):
    """NPC 대화 넘기기 — 선택지(keys 글자)가 보일 때까지: 글자 확인 → 없으면 대화창 한 번 누름 → 잠깐 기다림 → 다시 확인
    (예전엔 따로 연타했더니 선택지가 뜬 뒤에도 글자를 읽는 동안 몇 번 더 눌려서, 그 자리의 다른 선택지
     — 대화 끝내기 등 — 가 눌려 창이 닫히고 팔지 못했음 → 누를 때마다 선택지가 떴는지 먼저 확인)
    click() → 대화창 한 번 클릭 · ocr(영역) → 덩어리 목록 · wait(초) → 멈춤 확인 포함 대기
    pick(덩어리 목록) → 찾은 것 또는 None : keys 대신 직접 찾기
    → 찾은 선택지 덩어리 (못 찾으면 None)"""
    import time

    def find():
        boxes = ocr(DIALOG_AREA)
        return pick(boxes) if pick else find_text(boxes, *keys, exact=exact)
    end = time.time() + timeout
    b = find()
    while not b and time.time() < end:
        click()
        wait(SKIP_SETTLE)
        b = find()
    return b


def autocal(ocr, click, wait, aspect, found, status, wait_dialog=120.0):
    """판매 위치 자동 보정 — ocr(영역) → 덩어리 목록, click(위치), wait(초) (멈춤 확인 포함), aspect() → 창 너비 / 높이
    found: 찾은 위치를 바로바로 채움 (중간에 멈춰도 찾은 건 남음) · status(글) → 진행 상황
    끝나면 안내 글 목록"""
    import time
    notes = []
    # 1. 플레이어가 E 를 누를 때까지 (대화창 'Click to skip.' 또는 선택지가 보일 때까지)
    status("Press E in front of Captain Flarg")
    end, dlg = time.time() + wait_dialog, None
    while time.time() < end:
        boxes = ocr(DIALOG_AREA)
        dlg = dialog_point(boxes)
        if dlg or find_text(boxes, "sellfish"):
            break
        wait(0.4)
    else:
        raise RuntimeError("The dialog is not visible — press E in front of Captain Flarg")
    status("Dialog found — hands off now")
    wait(0.6)                                                # 대화창이 다 뜰 때까지
    boxes = ocr(DIALOG_AREA)
    dlg = dialog_point(boxes) or dlg
    if dlg:
        found["dialog_pos"] = dlg
    # 2. 대화를 넘겨서 [Sell Fish]
    sf = find_text(boxes, "sellfish")
    if not sf:
        if not found.get("dialog_pos"):
            raise RuntimeError("Could not find the dialog")
        sf = skip_dialog(lambda: click(found["dialog_pos"]), ocr, ("sellfish",), wait)      # 선택지가 뜰 때까지 넘기기
    if not sf:
        raise RuntimeError("Could not find the [Sell Fish] button")
    found["sell_fish_pos"] = [round(sf[1], 4), round(sf[2], 4)]
    if not found.get("dialog_pos"):
        notes.append("Could not find the dialog")
    # 3. 상점 (Fishing Shop 제목 · Sell All 버튼으로 크기를 잼)
    status("Opening the shop")
    click(found["sell_fish_pos"])
    title = sa = None
    for _ in range(8):
        wait(0.6)
        boxes = ocr(None)
        title, sa = find_text(boxes, "fishingshop"), find_text(boxes, "sellall", exact=True)
        if title and sa:
            break
    if not (title and sa):
        raise RuntimeError("Could not find the shop (Fishing Shop · Sell All)")
    wait(0.4)                                                # 여는 애니메이션이 끝난 뒤 한 번 더
    boxes = ocr(None)
    title, sa = find_text(boxes, "fishingshop") or title, find_text(boxes, "sellall", exact=True) or sa
    geo = shop_layout(boxes, title, sa, aspect())
    found["sell_all_pos"] = [round(sa[1], 4), round(sa[2], 4)]
    found["first_fish_pos"] = geo["first_fish_pos"]
    found["shop_close_pos"] = geo["shop_close_pos"]
    # 4. 확인 Sell: 첫 칸 → Sell All → 확인창에서 Sell 자리만 재고 Cancel (실제로 팔지는 않음)
    status("Checking the confirm window (does not sell)")
    click(found["first_fish_pos"])
    wait(0.6)
    click(found["sell_all_pos"])
    conf = None
    for _ in range(4):
        wait(0.6)
        conf = find_confirm(ocr(None))
        if conf:
            break
    if conf:
        found["confirm_sell_pos"] = conf[0]
        click(conf[1])                                       # Cancel
        wait(0.6)
    else:
        found["confirm_sell_pos"] = geo["confirm_sell_pos"]
        notes.append("The confirm window did not open (no fish?) — the confirm Sell position is computed")
    # 5. X 로 상점 닫기
    status("Closing the shop")
    click(found["shop_close_pos"])
    wait(0.8)
    if find_text(ocr(None), "fishingshop"):
        notes.append("The shop would not close — pick the shop close X manually")
    return notes
