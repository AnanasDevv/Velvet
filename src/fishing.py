# -*- coding: utf-8 -*-
"""
매크로 탭 · 자동 낚시 (제자리 낚시)
상태 기계: 매번 화면을 보고 지금 상태를 정한 뒤 그 상태에 맞는 행동만 함 → 클릭 하나를 놓치거나 화면이 늦게 바뀌어도 다음 번에 바로잡힘
  · 대기(파란 Fish)  → Fish 클릭 · CAST_WAIT 초 안에 안 바뀌면 다시 · cast_retry 번 넘으면 인벤토리 가득
  · 입질 대기(빨간 Exit) → 기다림 · bite_max 초 넘거나 다른 기능이 자리를 달라 하면 Exit
  · 릴링(릴링 바가 보임) → 릴링 → Fish 버튼이 다시 보일 때까지 결과창 X 를 0.1초마다 (그 사이 제목 색으로 결과 기록)
  · 알 수 없음 3초 이상 → X 한 번 (처음부터 결과창이 떠 있던 경우 등)
- 상태는 화면 픽셀 색으로만 판단 (가운데 문구는 랜덤이라 안 읽음)
  · 릴링 바: 왼쪽부터 차는 막대 끝(◇ 표시) = 내 위치, 막대 색이 아닌 색 덩어리 = 물고기 구간
    (바가 떠 있는지는 색 있는 칸으로 봄 — 막대가 거의 비어도 구간은 보임 · 막대는 청록 ~ 파랑 폭넓게)
    막대와 구간이 겹친 부분은 구간 색이 밝게 보임 · 클릭하면 내 위치가 오른쪽으로, 안 누르면 왼쪽으로 떨어짐
    → 구간 왼쪽 끝 근처로 떨어질 때만 눌러서 구간 안에 붙잡아 둠 (구간을 벗어나기 조금 전에 미리 누름 · EDGE_MARGIN)
  · 결과창 제목 색: 하늘색 = 성공 / 회색 = 쓰레기 / 빨강 = 실패
- 위치는 전부 로블록스 창 기준 비율 → 창 크기가 바뀌어도 그대로
"""
import threading
import time

import macro

DEFAULTS = {
    "bite_max": 60.0,      # 입질 최대 대기 (초) — 넘으면 Exit 누르고 다시 던짐
    "lead_ms": 0,          # 떨어지는 속도를 보고 이만큼 미리 누름 (ms · 0 = 지금 위치 그대로)
    "target_pct": 0,       # 목표 위치: 구간 왼쪽 끝에서 구간 폭의 몇 % (0 = 왼쪽 변 · 50 = 가운데)
    "deadband": 0.0,       # 목표 위치에서 이만큼(바 폭 비율) 더 왼쪽에 있어야 누름
    "click_ms": 25,        # 한 번 누르는 시간 (ms)
    "click_gap_ms": 45,    # 클릭 사이 최소 간격 (ms)
    "cast_retry": 3,       # Fish 를 눌러도 안 바뀌면 다시 누르는 횟수 (넘으면 인벤토리 가득)
    "debug_log": False,    # 릴링 기록(fishing_log.csv) 저장 — 문제 확인용
}
REEL_FRAME = 0.008       # 릴링 중 화면 읽는 최소 간격 (초)
# 아래 세 값은 물리 모델(누를 때마다 힘이 쌓임 · 누른 걸 놓음 · 입력 지연 0~100ms)로 수백 번 돌려서 고른 값
RISE_GAIN = 2.0          # 목표까지 거리(px) × 이 값 = 허용하는 올라가는 속도 (px/초)
RISE_MAX = 0.5           # 허용하는 올라가는 속도 최대 (바 폭 × 이 값 / 초)
CLICK_SETTLE = 0.2       # 누른 뒤 효과가 보일 때까지 다시 안 누르는 최대 시간 (초)
# 구간을 벗어나기 전에 미리 누름 (FishSol 의 Advanced Detection 과 같은 생각 · 그쪽은 25px/404px ≈ 6% · 여기는 4%)
# 전에는 구간 왼쪽 변까지 다 떨어진 뒤에 눌러서, 화면 · 입력이 늦는 만큼 매번 구간 밖으로 나갔다 들어왔음
EDGE_MARGIN = 0.04       # 구간 왼쪽 끝에서 이만큼(바 폭 비율) 안쪽에 오면 누름
EDGE_ZONE = 0.35         # 단, 구간 폭의 이 비율까지만 (좁은 구간에서 가운데까지 올라가지 않게)
EDGE_K_MAX = 1.6         # 미리 누르는 폭 자동 조절 범위 (오른쪽으로 넘어가면 줄이고 · 왼쪽으로 빠지면 늘림)
RECLICK = 0.06           # 눌렀는데도 구간 밖(왼쪽)에서 계속 떨어지고 있으면 이 시간 뒤 바로 다시 누름 (초)
LEAD_MAX = 0.1           # 떨어지는 중엔 'Time until the press shows on screen'만큼 미리 봄 — 그 최대 (초)
REEL_MAX = 15.0          # 미니게임 최대 길이 (초) — 넘으면 멈춘 걸로 보고 닫기
REEL_GONE = 0.6          # 바 · ◇ 신호가 둘 다 이만큼 안 보여야 미니게임 끝으로 봄 (초)
# 낚시 창 ◇ 표시 (낚시 창 영역 안 비율) — 대기 땐 왼쪽(IDLE) 자리, 미니게임 땐 창이 넓어지며 오른쪽(REEL) 자리로 옮겨감
# 1920x1080 에서 미니게임 자리 (1175,836) · 대기 자리 (1146,835)
DIAMOND_IDLE = (0.9268, 0.8264)          # 대기 창 기준
DIAMOND_REEL = (0.9931, 0.8333)          # 대기 창 기준 (미니게임 창을 따로 지정 안 했을 때)
DIAMOND_IDLE_R = (0.8735, 0.8239)        # 미니게임 창 기준
DIAMOND_REEL_R = (0.9317, 0.8310)        # 미니게임 창 기준
FINISH_GAP = 0.1         # 낚은 뒤 Fish 버튼이 다시 보일 때까지 결과창 X 를 누르는 간격 (초)
FINISH_MAX = 10.0        # 그래도 Fish 버튼이 안 보이면 이 시간 뒤 다시 상태 확인부터
HOLD_MAX = 600          # 다른 기능에 자리를 비켜 주는 최대 시간 (초) — 넘으면 낚시를 이어감
RELOC_AFTER = 30        # 낚시 화면(Fish · Exit · 미니게임)이 이만큼(초) 안 보이면 낚시 장소로 다시 이동
CAST_WAIT = 3.0         # 느린 던지기가 Exit 로 바뀌기 전에 다시 눌러 취소하지 않게 기다림 (모바일과 같음)
FIND_X_AFTER = 3.5       # 낚은 뒤 이 시간 동안 (그 전에는 보정한 X 자리만 누름) Fish 버튼이 안 보이면 결과창 X 를 화면에서 찾아서 누름 (결과창이 다른 자리에 뜨거나 깨질 때)
FULL_WORDS = ("cannot fish", "inventory space", "not have enough", "inventory")   # 인벤토리 가득 알림 글자
POS_KEYS = (("fish_btn", "Fish button"), ("close_pos", "Result window X"), ("title_pos", "Result window title"))

# 창 영역 → 안쪽 위치 (창 영역 안에서의 비율 · 0 = 왼쪽/위, 1 = 오른쪽/아래)
# 1920x1080 전체 화면 기준으로 잰 값: 낚시 창(Fish 버튼이 보일 때 흰 꺾쇠 테두리) (741,716)~(1178,860),
# 결과창(흰 꺾쇠 테두리) (780,316)~(1140,765) · 창 크기가 바뀌어도 안쪽 배치는 같은 비율이라고 봄
PANEL_LAYOUT = {"fish_btn": (0.2494, 0.8264), "bar_region": (0.0389, 0.2847, 0.9703, 0.4722)}
# 미니게임 창은 대기 창보다 넓음 (1920x1080 에서 (711,718)~(1209,860)) → 따로 지정하면 릴링 바를 이 창 기준으로 계산
# 릴링 바는 1920x1080 에서 (758,757)~(1165,784)
REEL_LAYOUT = {"bar_region": (0.0944, 0.2746, 0.9116, 0.4648)}
RESULT_LAYOUT = {"close_pos": (0.9222, 0.0579), "title_pos": (0.4972, 0.0913)}
WINDOW_KEYS = {"panel_region": PANEL_LAYOUT, "reel_region": REEL_LAYOUT, "result_region": RESULT_LAYOUT}


def layout_from(region, layout):
    """Window area [x1, y1, x2, y2] (Roblox window ratio) → {key: position or area} (Roblox window ratio)"""
    x1, x2 = sorted((region[0], region[2]))
    y1, y2 = sorted((region[1], region[3]))
    w, h = x2 - x1, y2 - y1
    out = {}
    for key, rel in layout.items():
        pts = [round(x1 + rel[i] * w, 4) if i % 2 == 0 else round(y1 + rel[i] * h, 4) for i in range(len(rel))]
        out[key] = pts
    return out


# ---------------------------------------------------------------- 화면 분석 (순수 함수 · 테스트 가능)
def _np(data, w, h):
    import numpy as np
    return np.frombuffer(data, dtype=np.uint8).reshape(h, w, 4)[:, :, 2::-1].astype(np.int16)   # BGRA → RGB


def find_close_x(rgb, H, want=None, relaxed=False):
    """화면(RGB) 안에서 흰 × 버튼 → (가운데 x, y) 또는 None · H = 창 높이 · want: 원래 X 자리 (있으면 가장 가까운 것)
    결과창이 가끔 지정한 자리보다 위 · 아래 · 옆에 뜨거나, 낚시 창과 겹쳐서 깨진 채로(작게 · 흐리게 · 테두리에 붙어서) 뜸
    → 테두리 선 · 큰 덩어리는 빼고, 작은 × 모양 중 어두운 창 바탕 위에 있는 것만 찾음 (가벼운 픽셀 검사)"""
    import numpy as np
    try:
        import cv2
    except ImportError:
        return None
    white = rgb.min(axis=2) > 150
    _n, lab, stats, _c = cv2.connectedComponentsWithStats(white.astype(np.uint8), connectivity=8)
    # 창 테두리(긴 선) · 하늘 같은 큰 밝은 덩어리는 빼고 봄 (X 바로 옆에 테두리가 붙어 있어도 찾게)
    big = np.zeros(len(stats), bool)
    big[1:] = (np.maximum(stats[1:, 2], stats[1:, 3]) > 0.05 * H) | (stats[1:, 4] > (0.04 * H) ** 2)
    clean = white & ~big[lab]
    dark = rgb.max(axis=2) < 95
    best, best_d = None, None
    for i in range(1, len(stats)):
        x1, y1, bw, bh, n = stats[i]
        if big[i]:
            continue
        x2, y2 = x1 + bw - 1, y1 + bh - 1
        if not (0.004 * H <= bw <= 0.035 * H and 0.004 * H <= bh <= 0.035 * H and 0.7 <= bw / bh <= 1.4):
            continue
        if not 0.15 <= n / (bw * bh) <= 0.65:                  # 가는 대각선 두 줄
            continue
        m = max(bw, bh)                                        # 글자 x 가 아니라 따로 떨어진 버튼인지 (둘레가 비어 있어야 함)
        ring = clean[max(0, y1 - m):y2 + m + 1, max(0, x1 - m):x2 + m + 1]
        if int(ring.sum()) - n > 0.15 * n:
            continue
        sub = lab[y1:y2 + 1, x1:x2 + 1] == i

        def diag(flip, k=9):
            hit = 0
            for j in range(1, k):
                t = j / k
                yy, xx = int(t * (bh - 1)), int((1 - t if flip else t) * (bw - 1))
                hit += bool(sub[max(0, yy - 1):yy + 2, max(0, xx - 1):xx + 2].any())
            return hit / (k - 1)
        if diag(False) < 0.85 or diag(True) < 0.85:
            continue
        # 창 안쪽 X 는 어두운 창 바탕 위에 있음 (왼쪽이나 아래가 어두움) → 게임 화면 속 비슷한 무늬는 뺌
        # (relaxed: 결과창 안 오른쪽 위만 볼 때 — 쓰레기 결과창처럼 바탕이 밝아도 됨)
        left = dark[y1:y2 + 1, max(0, x1 - 5 * m):max(0, x1 - m)]
        below = dark[y2 + m:y2 + 5 * m, x1:x2 + 1]
        if not relaxed and not ((left.size and left.mean() > 0.6) or (below.size and below.mean() > 0.6)):
            continue
        c = ((x1 + x2) / 2, (y1 + y2) / 2)
        d = ((c[0] - want[0]) ** 2 + (c[1] - want[1]) ** 2) if want else c[1]
        if best is None or d < best_d:
            best, best_d = c, d
    return best


def find_result_close(rgb, H):
    """화면 → 결과창(흰 꺾쇠 · 세로로 긴 창)을 찾아서 그 창의 X 자리 (x, y) 또는 None
    쓰레기(Fish Caught...?) 결과창은 크기 · 바탕이 달라서 보정한 X 자리도, 어두운 바탕 위 X 찾기도 빗나갈 수 있음
    → 창 오른쪽 위에서 X 를 바탕 검사 없이 다시 찾고, 그래도 없으면 창 비율(RESULT_LAYOUT)로 계산한 자리"""
    W = rgb.shape[1]
    for x1, y1, x2, y2 in find_frames(rgb):
        w, h = x2 - x1, y2 - y1
        if h <= 0 or not (0.35 <= w / h <= 1.6) or h < H * 0.25 or abs((x1 + x2) / 2 - W / 2) > W * 0.15:
            continue
        sx, sy = x1 + int(w * 0.6), max(0, y1 - int(h * 0.03))
        sub = rgb[sy:y1 + int(h * 0.25), sx:min(W, x2 + int(w * 0.05))]
        if sub.size:
            f = find_close_x(sub, H, relaxed=True)
            if f:
                return sx + f[0], sy + f[1]
        cx, cy = RESULT_LAYOUT["close_pos"]
        return x1 + w * cx, y1 + h * cy
    return None


def button_state(rgb):
    """Pixels around the Fish/Exit button → 'fish' (blue) / 'exit' (red) / None (neither · another window covers it)"""
    r, g, b = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
    n = max(1, r.size)
    # 진짜 버튼은 어두운 바탕에 색 글자 · 테두리만 있음 (어두운 칸 80% 이상) — 결과창이 떠서 낚시 창이 사라지면
    # 그 자리 뒤의 게임 화면(파랑 · 빨강 줄무늬 계단 등 밝은 색)이 보이는데, 이걸 Fish/Exit 로 잘못 보고
    # X 를 멈추거나 Fish 를 눌러 대다 'Inventory full'으로 멈추던 문제 → 어두운 바탕이 아니면 버튼 아님
    if float((rgb.max(axis=2) < 70).mean()) < 0.45:
        return None
    blue = int(((b > 140) & (b > r + 45) & (b > g + 20)).sum())
    red = int(((r > 150) & (r > g + 60) & (r > b + 40)).sum())
    if max(blue, red) < n * 0.01:
        return None
    return "fish" if blue >= red else "exit"


FAIL_RGB = (255, 65, 65)       # 'Fishing Failed' 글자 색 (정확히 이 색만 실패 — Hell 바이옴 물고기 등 다른 빨강은 성공)
JUNK_RGB = (186, 186, 186)     # 'Fish Caught...?' 글자 색 (쓰레기)


def classify_title(rgb):
    """결과창 제목 주변 픽셀 → 'fail' / 'junk' / 'success' / None
    실패 · 쓰레기는 정해진 글자 색일 때만 · 흰색 · 하늘색 · 다른 빨강 등 그 밖의 밝은 제목은 전부 성공"""
    n = max(1, rgb.shape[0] * rgb.shape[1])
    h = rgb.shape[0]

    def near(c, tol=8):
        return (abs(rgb[:, :, 0] - c[0]) <= tol) & (abs(rgb[:, :, 1] - c[1]) <= tol) & (abs(rgb[:, :, 2] - c[2]) <= tol)

    def title_like(mask, least):
        """제목 글자 모양인지: 충분히 많고 · 가로로 넓게 퍼지고 · 여러 줄에 걸침
        (미니게임 창의 빨간 '0.0' 남은 시간 · 흰 테두리 줄 같은 걸 제목으로 착각하지 않게)"""
        return int(mask.sum()) >= least and mask.any(axis=0).mean() >= 0.3 and int(mask.any(axis=1).sum()) >= max(4, h * 0.15)
    need = max(12, n * 0.006)
    fail, junk = near(FAIL_RGB), near(JUNK_RGB)
    mx, mn = rgb.max(axis=2), rgb.min(axis=2)
    other = ((mn >= 232) | ((mx >= 220) & (mx - mn >= 50))) & ~fail                     # 흰색 · 밝은 색 글자
    if title_like(fail, need):
        return "fail"
    if title_like(other, need):
        return "success"
    if title_like(junk, max(20, n * 0.02)):
        return "junk"
    return None


def _colored(band):
    """바 가운데 줄 → 색이 있는 칸 (막대 · 구간) — 어두운 바탕 · 흰 글자 · 회색 테두리는 아님
    막대 · 구간 색은 매번 다를 수 있어서(청록 · 파랑 · 분홍 …) 특정 색이 아니라 'Saturated and not dark'으로 봄"""
    mx, mn = band.max(axis=1), band.min(axis=1)
    return ((mx - mn) > 50) & (mx > 90)


def _left_ok(band):
    """릴링 바 모양인지: 왼쪽 끝이 'Dark background' 또는 'Bar color' (막대는 항상 왼쪽 끝부터 참) · 아니면 빈 칸이 조금은 있어야 함
    낚시 창이 사라져서 뒤의 게임 화면(빨강 · 파랑 바닥 등)이 보일 때 그걸 릴링 바로 착각하지 않게"""
    import numpy as np
    n = max(3, int(band.shape[0] * 0.04))
    head = np.median(band[:n], axis=0)
    if head.max() < 45 or _is_fill(head):
        return True
    # 구간이 왼쪽 끝에 붙어 있으면 왼쪽 끝이 구간 색 → 이땐 어두운 바탕(빈 칸)이 어느 정도 있으면 바로 봄
    return bool((band.max(axis=1) < 45).mean() >= 0.08)


def bar_present(rgb):
    """바 가운데 줄 몇 개만 잡은 이미지 → 릴링 바가 떠 있는지 (입질 대기용 가벼운 확인)
    막대가 거의 비어 있어도 물고기 구간은 항상 보이므로 'Colored cell'이 조금이라도 있고, 왼쪽 끝이 바 모양이면 떠 있는 것"""
    import numpy as np
    band = np.median(rgb, axis=0)
    return int(_colored(band).sum()) >= max(4, band.shape[0] * 0.03) and _left_ok(band)


def _is_fill(px):
    """왼쪽부터 차는 막대 색 (청록 ~ 파랑) — 스크린샷에서 본 값: (33,144,170) (36,151,169) (44,135,175) (36,92,167)
    전에는 초록이 95 이상이어야 했는데 (36,92,167) 처럼 더 파란 막대를 못 봐서 넓힘
    구간 색과는 겹치지 않게: 남색 구간 (29,60,129) · 초록 (50,203,110) · 보라 (149,97,210) 등은 아님"""
    r, g, b = px[..., 0], px[..., 1], px[..., 2]
    return (r < 100) & (g >= 80) & (b >= 140) & ((b - g) >= -15) & ((b - g) <= 85)


# ---------------------------------------------------------------- 자동 보정 (창 테두리 찾기)
# 낚시 창들은 네 모서리에 흰 꺾쇠(ㄱ자)가 있음 → 그 꺾쇠로 창 테두리를 px 단위로 찾음 (사람이 드래그하면 몇 px 씩 어긋남)
# 가로 : 세로 비율로 어떤 창인지 구분 — 1920x1080 기준 대기 창 437x144 (3.0) · 미니게임 창 498x142 (3.5) · 결과창 360x449 (0.8)
WINDOW_SHAPES = {"panel_region": (2.7, 3.25), "reel_region": (3.3, 3.9), "result_region": (0.65, 0.95)}
REEL_FROM_PANEL = 498 / 437          # 미니게임 창은 대기 창과 가운데 · 위아래가 같고 가로만 이만큼 넓음


def _runs(mask, axis, reverse):
    """Number of True cells connected in one direction from each cell"""
    import numpy as np
    out = np.zeros(mask.shape, np.int32)
    n = mask.shape[axis]
    idx = range(n - 1, -1, -1) if reverse else range(n)
    prev = None
    for i in idx:
        cur = mask[:, i] if axis == 1 else mask[i, :]
        val = (prev + 1) * cur if prev is not None else cur.astype(np.int32)
        if axis == 1:
            out[:, i] = val
        else:
            out[i, :] = val
        prev = val
    return out


def find_frames(rgb, lo=None):
    """화면 → 흰 꺾쇠로 둘러싸인 창들 [(x1, y1, x2, y2), ...] (px · 바깥 모서리)
    네 모서리 모두에 ㄱ자 꺾쇠(가로 · 세로 팔이 화면 폭의 0.4% 이상)가 있어야 창으로 봄 → 글자 · 아이콘은 걸러짐
    꺾쇠 바깥에 흐린 회색 테두리가 한 겹 더 있으면 (창 크기가 바뀌어 번진 경우 · 모바일) 215 기준으론 모서리가 그 점들과 붙음
    → 더 밝은 기준(238)으로 한 번 더 찾아서 새로 나온 창만 뒤에 붙임 (모바일 버전과 같음)"""
    if lo is None:
        out = find_frames(rgb, 215)
        for f in find_frames(rgb, 238):
            if all(max(abs(f[i] - g[i]) for i in range(4)) > 6 for g in out):
                out.append(f)
        return out
    import numpy as np
    H, W = rgb.shape[:2]
    mn, mx = rgb.min(axis=2), rgb.max(axis=2)
    white0 = (mn > lo) & ((mx - mn) < 35)
    white = white0
    # 1px 두껍게 (꺾쇠 선이 압축 · 크기 변경 때문에 한 칸씩 지그재그로 끊긴 경우를 이어 줌) — 모서리 위치는 마지막에 원래 칸으로 맞춤
    p = np.pad(white, 1)
    white = p[1:-1, 1:-1] | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:]
    arm = max(6, int(W * 0.004))
    r, l = _runs(white, 1, True), _runs(white, 1, False)
    d, u = _runs(white, 0, True), _runs(white, 0, False)

    def pts(cond):
        ys, xs = np.where(cond)
        return list(zip(xs.tolist(), ys.tolist()))
    pad = np.pad(white, 1)
    up_n, left_n = pad[:-2, 1:-1], pad[1:-1, :-2]
    down_n, right_n = pad[2:, 1:-1], pad[1:-1, 2:]
    tl = pts(white & (r >= arm) & (d >= arm) & ~up_n & ~left_n)
    br = pts(white & (l >= arm) & (u >= arm) & ~down_n & ~right_n)
    tr = white & (l >= arm) & (d >= arm)
    bl = white & (r >= arm) & (u >= arm)

    def snap(x1, y1, x2, y2):
        """Pulls corners pushed out by thickening back to the end of the original white cell"""
        a = white0[max(0, y1 - 1):y1 + 4, max(0, x1 - 1):x1 + 4]
        b = white0[max(0, y2 - 3):y2 + 2, max(0, x2 - 3):x2 + 2]
        if a.any():
            ys, xs = np.where(a)
            x1, y1 = max(0, x1 - 1) + int(xs.min()), max(0, y1 - 1) + int(ys.min())
        if b.any():
            ys, xs = np.where(b)
            x2, y2 = max(0, x2 - 3) + int(xs.max()), max(0, y2 - 3) + int(ys.max())
        return x1, y1, x2, y2

    def near(mask, x, y, k=3):
        return mask[max(0, y - k):y + k + 1, max(0, x - k):x + k + 1].any()
    frames = []
    for (x1, y1) in tl:
        best = None                              # 이 왼쪽 위 모서리의 짝 중 가장 가까운 것 (더 아래 다른 UI 의 꺾쇠와 이어 붙이지 않게)
        for (x2, y2) in br:
            w, h = x2 - x1, y2 - y1
            if w < W * 0.1 or w > W * 0.5 or h < arm * 3:
                continue
            if (best is None or w * h < best[0]) and near(tr, x2, y1) and near(bl, x1, y2):
                best = (w * h, x2, y2)
        if best:
            frames.append(snap(x1, y1, best[1], best[2]))
    # 같은 창이 여러 번 잡히면 하나로 (가장 큰 것)
    frames.sort(key=lambda f: -(f[2] - f[0]) * (f[3] - f[1]))
    out = []
    for f in frames:
        if all(abs(f[0] - g[0]) > 6 or abs(f[1] - g[1]) > 6 for g in out):
            out.append(f)
    return out


def autocal(rgb):
    """Roblox window screen → found window area {"panel_region" | "reel_region" | "result_region": [비율 x1, y1, x2, y2]}
    대기 창만 보이면 미니게임 창은 대기 창으로 계산 (가운데 같고 가로만 넓음)"""
    H, W = rgb.shape[:2]
    found = {}
    for (x1, y1, x2, y2) in find_frames(rgb):
        ratio = (x2 - x1) / max(1, y2 - y1)
        for key, (lo, hi) in WINDOW_SHAPES.items():
            if lo <= ratio <= hi and key not in found:
                found[key] = [round(x1 / W, 4), round(y1 / H, 4), round(x2 / W, 4), round(y2 / H, 4)]
    if "panel_region" in found and "reel_region" not in found:
        x1, y1, x2, y2 = found["panel_region"]
        c, half = (x1 + x2) / 2, (x2 - x1) / 2 * REEL_FROM_PANEL
        found["reel_region"] = [round(c - half, 4), y1, round(c + half, 4), y2]
        found["_reel_derived"] = True
    return found


def find_bar_rows(rgb, guess_top, bar_h):
    """릴링 바 테두리로 바의 실제 위치 찾기 → (바 안쪽 맨 윗줄, 바 안쪽 높이, 바 왼쪽 끝 x, 오른쪽 끝 x) 또는 None
    바 위 · 아래엔 가로로 쭉 이어진 회색 테두리 줄이 있음 (위: 밝은 회색 · 아래: 밝거나 어두운 회색)
    지정한 영역이 몇 px 어긋나면 바 위의 ◇ 찾는 칸에 바 속 숫자(흰 글자)가 들어가 내 위치로 잘못 읽혔음 → 매번 맞춤"""
    h = rgb.shape[0]
    lo, hi = max(0, int(guess_top - bar_h)), min(h - 2, int(guess_top + bar_h))
    best = None
    def edge(row, lo_mean, hi_mean):
        # 테두리 줄은 반투명이라 막대 · 구간 위에선 그 색이 살짝 비침 → 'Bright and low-saturation' 칸으로 봄
        mx, mn, mean = row.max(axis=1), row.min(axis=1), row.mean(axis=1)
        return ((mx - mn) < 42) & (mean > lo_mean) & (mean < hi_mean)
    for r in range(lo, hi):
        if edge(rgb[r], 90, 200).mean() >= 0.75:
            if best is None or abs(r + 1 - guess_top) < abs(best + 1 - guess_top):
                best = r
    if best is None:
        return None
    # 테두리 줄이 이어진 가로 범위 = 바의 실제 왼쪽 · 오른쪽 끝 (2px 이하 끊김은 이어 붙임)
    g = edge(rgb[best], 90, 200)
    runs, cur, gap = [], None, 0
    for x in range(len(g)):
        if g[x]:
            cur = [x, x] if cur is None else [cur[0], x]
            gap = 0
        elif cur is not None:
            gap += 1
            if gap > 2:
                runs.append(cur)
                cur, gap = None, 0
    if cur is not None:
        runs.append(cur)
    x0, x1 = max(runs, key=lambda r: r[1] - r[0]) if runs else (0, rgb.shape[1] - 1)
    top = best + 1
    inner = bar_h
    for r in range(top + 3, min(h, top + int(bar_h * 1.6))):  # 아래 테두리 (밝거나 어두운 회색 줄)
        if edge(rgb[r], 40, 200).mean() >= 0.6:
            inner = r - top
            break
    return top, max(4, inner), int(x0), int(x1)


def _band(rgb, bar_top, bar_h):
    import numpy as np
    y0 = int(bar_top + bar_h * 0.35)
    y1 = max(y0 + 1, int(bar_top + bar_h * 0.65))
    return np.median(rgb[y0:y1], axis=0)                # 바 가운데 줄 (글자 노이즈를 줄이려고 여러 줄의 중앙값)


def learn_fill(rgb, bar_top, bar_h):
    """미니게임 시작 때 막대 색 배우기 → (r, g, b) 또는 None
    막대는 항상 바 왼쪽 끝부터 차 있음 (시작할 땐 내 위치가 가운데쯤) → 왼쪽 15% 의 색이 막대 색
    막대 색 범위(청록 ~ 파랑) 안이고 고르게 같은 색일 때만"""
    import numpy as np
    band = _band(rgb, bar_top, bar_h)
    w = band.shape[0]
    seg = band[max(1, int(w * 0.01)):max(3, int(w * 0.15))]
    ok = _colored(seg) & _is_fill(seg)
    if ok.mean() < 0.9:
        return None
    ref = np.median(seg[ok], axis=0)
    if float(np.abs(seg[ok] - ref).max(axis=1).mean()) > 12:
        return None
    return tuple(int(v) for v in ref)


def analyze_bar(rgb, bar_top, bar_h, fill_ref=None):
    """rgb: 릴링 바 + 그 위 ◇ 표시까지 잡은 이미지 / bar_top·bar_h: 그 안에서 바의 세로 위치
    fill_ref: 이번 미니게임의 막대 색 (learn_fill) — 있으면 그 색만 막대로 봄
    → {"present", "marker", "zone": (시작, 끝) 또는 None, "w"} (x 는 이미지 안 픽셀)"""
    import numpy as np
    h, w = rgb.shape[:2]
    band = _band(rgb, bar_top, bar_h)
    colored = _colored(band)
    present = colored.sum() >= max(4, w * 0.03) and _left_ok(band)
    out = {"present": bool(present), "marker": None, "zone": None, "zones": [], "w": w}
    if not present:
        return out
    mx, mn = band.max(axis=1), band.min(axis=1)
    texty = ((mx - mn) <= 50) & (mx > 90)               # 남은 시간 숫자 (흰 글자 · 글자 가장자리 회색)
    if fill_ref is not None:
        # 이번 막대 색을 알면: 바 안에서 'Not the bar color, an empty cell (dark), or a number'이 전부 구간
        # 막대와 구간이 겹친 곳은 두 색이 섞인 색이라 매번 다름 (청록 구간 → 밝은 하늘색 = 예전엔 막대로 읽힘,
        # 갈색 구간 → 회갈색 = 예전엔 색이 없다고 빠짐) → 구간을 놓치거나 일부만 봐서 엉뚱하게 눌렀음
        dist = np.abs(band - np.array(fill_ref, dtype=band.dtype)).max(axis=1)
        lit = mx > 75                                    # 빈 칸(어두운 바탕)이 아님
        fill = lit & (dist <= 22)
        white = mn > 185                                 # 숫자 글자 + 테두리 (막대 · 구간이 어둡게 비친 색)
        skip = white.copy()
        for k in (1, 2):
            skip[k:] |= white[:-k]
            skip[:-k] |= white[k:]
        zone = lit & ~fill & ~skip
    else:
        fill = colored & _is_fill(band)
        zone = colored & ~fill
        skip = texty
    xs = np.where(fill)[0]
    fill_end = int(xs.max()) if len(xs) else -1          # 막대 끝 (-1 = 비어 있음)
    # 물고기 구간: 가장 긴 덩어리 (위에 겹친 숫자 글자 · 4px 이하 틈은 이어 붙임)
    segs, cur, gap = [], None, 0
    for x in range(w):
        if zone[x]:
            if cur is None:
                cur = [x, x]
            cur[1], gap = x, 0
        elif cur is not None:
            if skip[x]:
                continue                                  # 숫자 글자 위는 틈으로 안 셈 (글자 테두리의 어두운 칸만 셈)
            gap += 1
            if gap > 4:
                segs.append(cur)
                cur, gap = None, 0
    if cur is not None:
        segs.append(cur)
    segs = [(int(a), int(b)) for a, b in segs if b - a >= 3]
    out["zones"] = segs                                  # 구간 후보 전부 (가운데 숫자 글자 조각 등이 섞일 수 있음 → ReelControl 이 고름)
    best = max(segs, key=lambda z: z[1] - z[0], default=None)
    if best is not None and best[1] - best[0] >= max(3, w * 0.02):
        out["zone"] = best
    # 내 위치: 바 위쪽 ◇ 표시(밝은 흰색)의 가로 위치 → 없으면 청록 막대 오른쪽 끝
    if bar_top >= 3:
        top = rgb[max(0, int(bar_top - bar_h * 1.7)):int(bar_top) - 1]
        cnt = (top.min(axis=2) > 185).sum(axis=0).astype(float)
        # 바 테두리 · 창 테두리 같은 세로선은 빼고 (위아래로 거의 다 흰데 옆 칸은 비어 있는 줄)
        # 예전엔 양 끝 3% 를 통째로 뺐는데, 구간이 바 왼쪽 끝에 붙으면 ◇ 도 거기 있어서 못 찾고 클릭을 멈췄음
        rows = max(1, top.shape[0])
        side = np.maximum(np.concatenate([[0, 0], cnt[:-2]]), np.concatenate([cnt[2:], [0, 0]]))
        cnt[(cnt >= rows * 0.8) & (side < cnt * 0.3)] = 0
        if cnt.sum() >= 6:
            # ◇ 표시는 폭이 좁은 덩어리 → 가장 많이 모인 곳(표시 폭만큼) 기준으로 가중 평균
            k = max(5, int(w * 0.05))
            dens = np.convolve(cnt, np.ones(k), mode="same")
            c = int(dens.argmax())
            lo, hi = max(0, c - k), min(w, c + k + 1)
            seg = cnt[lo:hi]
            if seg.sum() >= 6:
                out["marker"] = float((np.arange(lo, hi) * seg).sum() / seg.sum())
                # ◇ 가 바 끝에 있으면 반쪽만 보여 가운데가 안쪽으로 밀림 → 끝에 닿아 있으면 끝으로
                if cnt[:2].max() >= cnt.max() * 0.5:
                    out["marker"] = 0.0
                elif cnt[-2:].max() >= cnt.max() * 0.5:
                    out["marker"] = float(w - 1)
    # 막대 끝으로 본 내 위치 (막대가 구간과 겹치면 겹친 부분은 구간 색으로 보여 막대가 구간 왼쪽 끝에서 끊김 → 그땐 모름)
    end = max(0, fill_end)
    z = out["zone"]
    fill_pos = float(end) if (z is None or not (z[0] - 3 <= end <= z[1] + 2)) else None
    # 막대 끝 바로 뒤가 빈 바가 아니면(남은 시간 숫자 · 구간이 겹침) 막대 끝이 일찍 끊겨 보인 것일 수 있음 → 막대 끝은 안 믿음
    # (숫자 테두리가 막대 끝을 몇 px 가려서 'Below the segment'로 잘못 보고 구간 한가운데서 클릭하던 문제)
    if fill_pos is not None and fill_end >= 0:
        after = slice(fill_end + 1, min(w, fill_end + 1 + max(8, int(w * 0.025))))
        if (colored | zone)[after].any() or texty[max(0, fill_end - 3):after.stop].any():
            fill_pos = None
    if out["marker"] is None:
        # ◇ 를 못 찾으면 막대 끝 · 막대가 아예 없으면 맨 왼쪽 (구간이 왼쪽 끝에 붙어 있어도)
        out["marker"] = 0.0 if fill_end < 0 else fill_pos
    elif fill_pos is not None and abs(out["marker"] - fill_pos) > max(12, w * 0.04):
        out["marker"] = fill_pos                         # ◇ 가 막대 끝과 너무 다르면 ◇ 를 잘못 찾은 것 (바 속 숫자 등) → 막대 끝을 믿음
    return out


def reel_target(zone, cfg, w, k=1.0):
    """Press base position = segment left end + segment width × target_pct% + the pre-press width (EDGE_MARGIN · auto-adjusted by k)"""
    zw = zone[1] - zone[0]
    return (zone[0] + zw * cfg.get("target_pct", DEFAULTS["target_pct"]) / 100.0
            + min(w * EDGE_MARGIN, zw * EDGE_ZONE) * k)


def reel_decision(marker, zone, vel, cfg, w, lead=0.0, k=1.0):
    """누를지: 내 위치가 기준 위치(reel_target) 이하면 누름
    lead: 떨어지는 중일 때 이 시간(초) 뒤의 위치로 봄 (누른 게 반영되기까지 그만큼 더 떨어지므로) · lead_ms 설정은 거기에 더함
    → 구간을 벗어나기 조금 전에 눌러서 튀어 오른 만큼 구간 안에 머물게 함 (가운데 기준이면 너무 자주 눌러 오른쪽으로 넘어감)"""
    if marker is None or zone is None:
        return False
    target = reel_target(zone, cfg, w, k)
    pred = marker + min(0.0, vel) * lead + vel * cfg.get("lead_ms", DEFAULTS["lead_ms"]) / 1000.0
    if max(marker, pred) > (zone[0] + zone[1]) / 2:
        return False                                      # 구간 가운데보다 오른쪽이면 절대 안 누름 (오른쪽으로 넘어가는 것 방지)
    return pred <= target - cfg.get("deadband", 0) * w


# ---------------------------------------------------------------- 실행기
class Stopped(Exception):
    pass


class Fisher:
    LABEL = "Auto fishing"

    def __init__(self, get_cfg, log, on_full=None, on_user_stop=None):
        self.get_cfg = get_cfg              # () -> mfish 설정
        self.log = log
        self.on_full = on_full              # 인벤토리 가득 (판매 단계에서 연결)
        self.on_start = None                # 낚시를 시작할 때 (낚시 장소로 이동)
        self.on_user_stop = on_user_stop    # F7 로 멈춤
        self.stop_ev = threading.Event()
        self.thread = None
        self.lock = threading.Lock()
        self.state = {"msg": "Idle"}
        self.stats = {"success": 0, "junk": 0, "fail": 0, "unknown": 0, "full": 0}
        self.hold_req = threading.Event()   # 다른 기능(레어 바이옴 팝핑 등)이 잠깐 자리를 달라고 함
        self.holding = threading.Event()    # 안전한 곳에서 멈춰 기다리는 중
        self.failed = False                 # 낚시 화면을 끝내 못 찾고 멈췄는지 (앱이 계속 다시 켜지 않게)
        self.reels = 0                      # 미니게임을 시작한 횟수 (낚시가 잘 되고 있는지)
        self.hold_cancel = True             # 비켜줄 때 던진 낚시를 Exit 로 취소할지 (급한 것만 · 아이템 사용은 끝날 때까지 기다림)
        self.holders = {}                   # 자리를 달라고 한 기능 {이름: 급한지} — 전부 돌려줘야 낚시를 이어감
        self.hold_lock = threading.Lock()
        self.diamond_ok = False             # 낚시 창 ◇ 가 미니게임 자리로 옮겨가는 걸 한 번이라도 봤는지 (◇ 위치가 맞음)
        self.no_focus = False               # 위치 지정 창이 떠 있는 동안: 로블록스를 앞으로 끌어오지 않음 (선택 창을 가리지 않게)

    # ---- 상태
    def running(self):
        return bool(self.thread and self.thread.is_alive())

    def snapshot(self):
        with self.lock:
            return dict(self.state, running=self.running(), stats=dict(self.stats))

    def _set(self, **kw):
        with self.lock:
            self.state.update(kw)

    @staticmethod
    def missing(cfg):
        miss = [name for key, name in POS_KEYS if key != "title_pos" and not cfg.get(key)]
        if not cfg.get("bar_region"):
            miss.append("Reeling bar area")
        return miss

    def start(self):
        if self.running():
            return False
        self.stop_ev = threading.Event()
        with self.hold_lock:
            self.holders.clear()
            self.hold_req.clear()
        self.holding.clear()
        self.thread = threading.Thread(target=self._run, args=(self.stop_ev,), daemon=True)
        self.thread.start()
        return True

    def stop(self):
        self.stop_ev.set()

    def hold(self, timeout=30.0, cancel=True, who="other"):
        """다른 기능이 쓰는 동안 안전한 곳(릴링이 끝난 뒤)에서 멈춰 기다리게 함 — 멈췄으면 True
        cancel: 입질을 기다리는 중이면 Exit 로 취소하고 바로 비켜줌 (레어 바이옴 팝핑 등 급한 것)
                / False 면 지금 던진 낚시가 끝날 때까지(입질 → 릴링 → 결과) 기다렸다가 비켜줌 (오토 아이템 사용)
        who: 자리를 달라는 기능 이름 — 여러 기능이 같이 달라고 하면, 전부 release 해야 낚시를 이어감"""
        if not self.running():
            return True
        with self.hold_lock:
            self.holders[who] = cancel
            self.hold_cancel = any(self.holders.values())
            self.hold_req.set()
        return self.holding.wait(timeout)

    def release(self, who="other"):
        with self.hold_lock:
            self.holders.pop(who, None)
            self.hold_cancel = any(self.holders.values())
            if not self.holders:
                self.hold_req.clear()

    # ---- 도우미
    def _check(self, stop):
        if stop.is_set():
            raise Stopped()
        if macro.key_down_now("f7"):
            stop.set()
            if self.on_user_stop:
                self.on_user_stop()
            raise Stopped()

    def _wait(self, sec, stop):
        end = time.time() + max(0.0, sec)
        while True:
            self._check(stop)
            left = end - time.time()
            if left <= 0:
                return
            time.sleep(min(0.03, left))

    def _hold_point(self, stop):
        if not self.hold_req.is_set():
            return
        self._set(msg="Yielding the spot to another feature")
        self.holding.set()
        end = time.time() + HOLD_MAX
        while self.hold_req.is_set():
            if time.time() > end:                 # 비켜 달라던 기능이 끝났는데 신호를 안 풀었음 → 낚시를 이어감
                self.log(f"Another feature has held the spot for over {HOLD_MAX // 60} minutes — fishing continues", "y")
                with self.hold_lock:
                    self.holders.clear()
                    self.hold_req.clear()
                break
            self._wait(0.2, stop)
        self.holding.clear()

    def _rect(self, stop):
        for _ in range(20):
            hwnd = macro.roblox_window_cached()
            rect = macro.client_rect(hwnd) if hwnd else None
            if rect and rect[2] > 50 and rect[3] > 50:
                if not self.no_focus:
                    macro.focus(hwnd)
                return rect
            self._wait(0.5, stop)
        raise RuntimeError("Could not find the Roblox window")

    def _click_ratio(self, pos, stop):
        end = time.time() + 330
        while self.no_focus and time.time() < end:   # 위치 지정 창이 떠 있으면 끝날 때까지 안 누름 (드래그를 망치지 않게 · 창은 최대 5분)
            self._wait(0.1, stop)
        rect = self._rect(stop)
        x, y = macro.to_screen(pos[0], pos[1], rect)
        macro.click(x, y)

    def _grab_box(self, sct, rect, pos, bw=0.045, bh=0.035):
        """Small box capture around a ratio position → RGB array"""
        x, y = macro.to_screen(pos[0], pos[1], rect)
        w, h = max(6, int(rect[2] * bw)), max(6, int(rect[3] * bh))
        img = sct.grab({"left": x - w // 2, "top": y - h // 2, "width": w, "height": h})
        return _np(bytes(img.bgra), img.width, img.height)

    def _band_box(self, rect, region):
        """Bar area (ratio) → a small capture box for just the middle rows of the bar (35–65%) (light check while waiting for a bite)"""
        x1, y1 = macro.to_screen(min(region[0], region[2]), min(region[1], region[3]), rect)
        x2, y2 = macro.to_screen(max(region[0], region[2]), max(region[1], region[3]), rect)
        bh = max(4, y2 - y1)
        return {"left": x1, "top": y1 + int(bh * 0.35), "width": max(8, x2 - x1), "height": max(1, int(bh * 0.3))}

    def _bar_geom(self, rect, region):
        """Bar area (ratio) → the screen box to capture (up to the ◇ marker, extended down a little for position calibration) + the bar position inside it"""
        x1, y1 = macro.to_screen(min(region[0], region[2]), min(region[1], region[3]), rect)
        x2, y2 = macro.to_screen(max(region[0], region[2]), max(region[1], region[3]), rect)
        bh = max(4, y2 - y1)
        extra = int(bh * 1.8)
        side = max(4, int((x2 - x1) * 0.05))        # 좌우로도 조금 넓게 (테두리로 바 끝을 다시 찾을 수 있게)
        box = {"left": x1 - side, "top": max(rect[1], y1 - extra), "width": max(8, x2 - x1) + side * 2, "height": 0}
        top_in = y1 - box["top"]
        box["height"] = top_in + bh + int(bh * 0.8)
        box["_x"] = (side, side + max(8, x2 - x1))   # 그 안에서 지정한 바의 가로 범위
        return box, top_in, bh

    # ---- 메인 (상태 기계)
    def _run(self, stop):
        cfg0 = self.get_cfg() or {}
        miss = self.missing(cfg0)
        try:
            if miss:
                self.log(f"{self.LABEL} skipped — settings needed: {', '.join(miss)}", "n")
                return
            self.log(f"{self.LABEL} starting", "g")
            self.failed = False
            if self.on_start:
                self._set(msg="Going to the fishing spot")
                self.on_start(stop)
                self._check(stop)
            # 화면 캡처는 CAPTUREBLT 없이 (ScreenGrabber) · 우선순위는 그대로 두고 릴링 중에만 타이머를 1ms 로
            with macro.ScreenGrabber() as sct:
                self._loop(sct, stop)
        except Stopped:
            self.log(f"{self.LABEL} stopped", "d")
        except Exception as e:
            self.log(f"{self.LABEL} error: {e}", "r")
        finally:
            self._set(msg="Idle")
            self.holding.clear()

    def _diamond_moved(self, sct, rect, cfg):
        """낚시 창 ◇ 가 미니게임 자리로 옮겨갔는지 (바와 따로 보는 두 번째 신호) — 창 영역이 하나도 없으면 None
        대기 자리는 대기 창 기준, 미니게임 자리는 미니게임 창 기준 (따로 지정 안 했으면 다른 창 기준으로 계산)
        미니게임 자리엔 대기 때도 창 테두리가 조금 걸리므로 'Whether the original seat is empty'도 같이 봄"""
        idle_win, reel_win = cfg.get("panel_region"), cfg.get("reel_region")
        if not idle_win and not reel_win:
            return None
        idle = (idle_win, DIAMOND_IDLE) if idle_win else (reel_win, DIAMOND_IDLE_R)
        reel = (reel_win, DIAMOND_REEL_R) if reel_win else (idle_win, DIAMOND_REEL)

        def white(win, rel):
            x1, x2 = sorted((win[0], win[2]))
            y1, y2 = sorted((win[1], win[3]))
            size = max(3, int(rect[2] * (x2 - x1) * 0.012))
            x, y = macro.to_screen(x1 + rel[0] * (x2 - x1), y1 + rel[1] * (y2 - y1), rect)
            img = sct.grab({"left": x - size, "top": y - size, "width": size * 2 + 1, "height": size * 2 + 1})
            return int((_np(bytes(img.bgra), img.width, img.height).min(axis=2) > 200).sum())
        return white(*reel) >= 6 and white(*idle) < 6

    def _read_state(self, sct, rect, cfg):
        """지금 화면 → 'reel' / 'maybe'(바만 보이고 ◇ 는 안 맞음) / 'idle'(Fish) / 'wait'(Exit) / None(알 수 없음)
        결과창은 여기서 판단하지 않음 — 입질 → 미니게임으로 넘어가는 순간엔 버튼도 바도 안 보여서 결과창 제목 자리에
        하늘 등이 보이는데, 이걸 결과창(회색 = 쓰레기)으로 잘못 보고 X 를 누르던 문제가 있었음 → 결과창은 릴링이 끝난 뒤에만 다룸"""
        if self._bar_seen(sct, rect, cfg):
            # 바와 ◇ 두 신호가 같이 맞아야 바로 미니게임으로 봄 (색이 잠깐 번쩍이는 화면을 착각하지 않게)
            moved = self._diamond_moved(sct, rect, cfg)
            if moved:
                self.diamond_ok = True               # ◇ 위치가 맞는 게 확인됨 → 이제부턴 ◇ 를 믿음
                return "reel"
            if moved is False and self.diamond_ok:
                return None                          # ◇ 가 맞는 걸 아는데 대기 자리 그대로 → 미니게임 아님 (뒤 배경 색 등)
            time.sleep(0.04)
            if self._bar_seen(sct, rect, cfg):
                # 창 영역이 없으면 바만 두 번 보이면 인정 · 있는데 ◇ 가 아직 확인 안 됐으면 'Probably' → 3번 이어지면 인정
                return "reel" if moved is None else "maybe"
        st = button_state(self._grab_box(sct, rect, cfg["fish_btn"]))
        if st == "fish":
            return "idle"
        if st == "exit":
            return "wait"
        return None

    def _bar_seen(self, sct, rect, cfg):
        img = sct.grab(self._band_box(rect, cfg["bar_region"]))
        return bar_present(_np(bytes(img.bgra), img.width, img.height))

    def _loop(self, sct, stop):
        cast_at, tries = None, 0          # 마지막 Fish 클릭 시각 · 반응 없던 횟수
        wait_at, unknown_at = None, None  # 입질 대기 시작 · 알 수 없는 화면 시작
        progress_at, rescues = time.time(), 0   # 마지막으로 미니게임이 시작된 시각 · 연속 복구 횟수
        known_at, relocs = time.time(), 0       # 마지막으로 낚시 화면(Fish · Exit · 미니게임)을 본 시각 · 낚시 장소로 다시 간 횟수
        maybe = 0                                # 'Only the bar is visible' 이 이어진 횟수
        while True:
            self._check(stop)
            cfg = dict(DEFAULTS, **(self.get_cfg() or {}))
            rect = self._rect(stop)
            st = self._read_state(sct, rect, cfg)
            now = time.time()
            # 감시: 입질 최대 대기 + 60초 동안 미니게임이 한 번도 안 열림 → 화면이 꼬인 것 → 복구 (3번 연속 안 되면 멈춤)
            if not self.hold_req.is_set() and now - progress_at > float(cfg["bite_max"]) + 60:
                rescues += 1
                if rescues > 3:
                    self.log("Could not find the fishing screen — auto fishing stopped (check the fishing spot · positions)", "r")
                    self.failed = True
                    self.stop_ev.set()
                    raise Stopped()
                self.log(f"Fishing has not progressed for a while — recovering the screen ({rescues}/3)", "y")
                self._rescue(cfg, stop, sct)
                progress_at = time.time()
                cast_at, tries, wait_at, unknown_at = None, 0, None, None
                continue
            if st == "maybe":                        # 바만 보이고 ◇ 는 안 맞음 (◇ 위치가 조금 어긋났을 수 있음)
                maybe = maybe + 1
                st = "reel" if maybe >= 3 else None
                if st is None:
                    self._wait(0.05, stop)
                    continue
            else:
                maybe = 0
            if st != "wait":
                wait_at = None
            if st is not None:
                unknown_at, known_at = None, now

            if st == "reel":
                cast_at, tries, relocs = None, 0, 0
                self.reels += 1
                progress_at, rescues = now, 0
                # 결과창 제목 자리의 'When there is no result window' 모습 (릴링 중엔 결과창이 없고, 낚시 중엔 카메라가 안 움직임)
                base = self._grab_box(sct, rect, cfg["title_pos"], 0.12, 0.05) if cfg.get("title_pos") else None
                self._reel(sct, rect, cfg, stop)
                self._finish(sct, cfg, stop, base)
                continue

            if st == "wait":                         # 던졌음 → 입질 기다리는 중
                cast_at, tries = None, 0
                wait_at = wait_at or now
                if self.hold_req.is_set() and self.hold_cancel:   # 레어 바이옴 팝핑 등 급함 → 던진 걸 취소하고 비켜줌
                    self._click_ratio(cfg["fish_btn"], stop)
                    self._wait(0.8, stop)
                    continue
                if now - wait_at > float(cfg["bite_max"]):
                    self.log(f"No bite for {cfg['bite_max']:g} seconds — Exit and cast again", "y")
                    self._click_ratio(cfg["fish_btn"], stop)
                    self._wait(1.0, stop)
                    continue
                self._set(msg="Waiting for a bite")

            elif st == "idle":                       # Fish 버튼 → 던지기 (안전한 곳이라 여기서 자리 양보)
                if self.hold_req.is_set():
                    self._hold_point(stop)
                    progress_at = time.time()        # 양보한 시간은 'No progress'으로 안 셈
                    continue
                # Fish 를 눌렀는데 오른쪽에 "Cannot Fish (no inventory space)" 알림 → 바로 인벤토리 가득 (3번 다시 안 눌러 봄)
                if cast_at is not None and cfg.get("notice_region") and now - cast_at >= 0.2:
                    text = macro.notice_check(sct, rect, cfg["notice_region"], FULL_WORDS)
                    if text:
                        self.log(f"Notice read: {' '.join(str(text).split())[:60]}", "d")
                        self._inventory_full(stop, tries + 1, notice=True)
                        cast_at, tries = None, 0
                        progress_at = time.time()    # 판매하러 다녀온 시간은 'No progress'으로 안 셈
                        continue
                if cast_at is None or now - cast_at > CAST_WAIT:
                    # 알림 OCR 등을 읽는 사이 Exit · 미니게임으로 바뀌었으면 재입력 · 가득 참 판정을 미룸
                    if self._read_state(sct, rect, cfg) != "idle":
                        continue
                    if cast_at is not None:
                        tries += 1
                        if tries >= int(cfg["cast_retry"]):
                            self._inventory_full(stop, tries)
                            cast_at, tries = None, 0
                            progress_at = time.time()
                            continue
                    self._set(msg="Fish click" + (f" ({tries + 1}th try)" if tries else ""))
                    self._click_ratio(cfg["fish_btn"], stop)
                    cast_at = time.time()

            else:                                    # 알 수 없음 (다른 창이 가림 · 로딩 등)
                unknown_at = unknown_at or now
                self._set(msg="Checking the fishing screen")
                # 다른 기능이 자리를 달라는데 낚시 화면이 2초 넘게 안 보임 = 낚는 중이 아님 → 바로 비켜줌 (못 비켜서 같이 멈춰 있지 않게)
                if self.hold_req.is_set() and now - unknown_at > 2.0:
                    self._hold_point(stop)
                    known_at = progress_at = time.time()
                    unknown_at = None
                    continue
                # 30초 동안 낚시 화면이 한 번도 안 보임 → 낚시 장소에 못 간 것 → 다시 이동 (2번까지 · 그래도 안 되면 멈춤)
                if self.on_start and not self.hold_req.is_set() and now - known_at > RELOC_AFTER:
                    if relocs >= 2:
                        self.log("The fishing screen still does not show after going back — auto fishing stopped (check the fishing spot · positions)", "r")
                        self.failed = True
                        self.stop_ev.set()
                        raise Stopped()
                    relocs += 1
                    self.log(f"The fishing screen has not shown for {RELOC_AFTER}s — moving to the fishing spot again ({relocs}/2)", "y")
                    self._set(msg="Going back to the fishing spot")
                    self.on_start(stop)
                    known_at = progress_at = time.time()
                    unknown_at = None
                    continue
                if now - unknown_at > 3.0:                # 결과창 등이 가리고 있을 수 있음 → X 한 번 (화면에서 찾은 X 먼저)
                    if not self._click_found_x(sct, rect, cfg, stop):
                        self._click_ratio(cfg["close_pos"], stop)
                    unknown_at = time.time()
                    self._wait(0.6, stop)
                    continue
            # 기다리는 동안은 0.1초마다만 봄 (화면 캡처는 로블록스를 버벅이게 할 수 있음)
            self._wait(0.1, stop)

    def _click_found_x(self, sct, rect, cfg, stop):
        """결과창 X 를 화면에서 찾아서 누름 → 눌렀으면 True
        1. 결과창(흰 꺾쇠 창) 자체를 찾아서 그 창의 X — 쓰레기(Fish Caught...?) 결과창처럼 크기 · 바탕이 다른 창도 됨
        2. 결과창 모양이 안 보이면: 화면 가운데 넓은 영역에서 어두운 바탕 위 X (원래 X 자리에서 가장 가까운 것)
           (낚시 창과 겹쳐 깨져서 X 가 작아지고 옆으로 밀린 경우)
        바탕이 밝은 결과창에선 2번이 게임 화면 속 엉뚱한 자리를 X 로 잡을 수 있어서 1번을 먼저 봄"""
        full = sct.grab({"left": rect[0], "top": rect[1], "width": rect[2], "height": rect[3]})
        found = find_result_close(_np(bytes(full.bgra), full.width, full.height), rect[3])
        if found:
            fx, fy = rect[0] + found[0], rect[1] + found[1]
            self.log("Finds the result window X by its shape and presses it", "d")
        else:
            x, y = macro.to_screen(cfg["close_pos"][0], cfg["close_pos"][1], rect)
            half = max(10, int(rect[3] * 0.06))
            left = min(x - half, rect[0] + int(rect[2] * 0.2))
            right = max(x + half, rect[0] + int(rect[2] * 0.8))
            top, h = rect[1] + int(rect[3] * 0.05), int(rect[3] * 0.7)
            img = sct.grab({"left": left, "top": top, "width": max(1, right - left), "height": h})
            found = find_close_x(_np(bytes(img.bgra), img.width, img.height), rect[3], want=(x - left, y - top))
            if not found:
                return False
            fx, fy = left + found[0], top + found[1]
            self.log("The result window opened elsewhere or is broken — finding and pressing X", "d")
        macro.move_to(int(fx) + 3, int(fy) + 3)         # 로블록스 버튼이 마우스를 인식하도록 근처로 옮겼다가
        time.sleep(0.03)
        macro.click(int(fx), int(fy))
        return True

    def _rescue(self, cfg, stop, sct=None):
        """Untangling the screen: presses the result window X a few times (the UI navigation backslash is not used) · presses an X found on screen if there is one"""
        self._set(msg="Recovering the screen")
        for _ in range(3):
            if not (sct and self._click_found_x(sct, self._rect(stop), cfg, stop)):
                self._click_ratio(cfg["close_pos"], stop)
            self._wait(0.5, stop)

    def _inventory_full(self, stop, tries, notice=False):
        self.stats["full"] += 1
        self.log("Inventory full notice (Cannot Fish) — the fishing inventory is full" if notice
                 else f"No response after pressing Fish {tries} times — the fishing inventory is full", "y")
        if self.on_full:
            self._set(msg="Inventory full — going to sell")
            if self.on_full(stop):          # 판매하고 낚시 장소로 돌아왔으면 이어서 낚시
                return
        self._set(msg="Inventory full — selling needed")
        self.stop_ev.set()
        raise Stopped()

    def _finish(self, sct, cfg, stop, base=None):
        """릴링이 끝난 뒤: Fish 버튼이 다시 보일 때까지 결과창 X 를 0.1초마다 누름 (결과창이 뜨자마자 닫혀서 가장 빠름)
        X 를 누르기 직전마다 결과창 제목 색을 봐서 결과를 기록 — 단, 릴링을 시작할 때(base · 결과창 없음)와 비교해
        제목 자리가 바뀌었을 때만 (결과창이 아직 안 떴을 때 그 자리의 하늘 · 배경을 결과로 잘못 읽지 않게)"""
        import numpy as np
        self._set(msg="Closing the result window")
        title = cfg.get("title_pos") if base is not None else None
        start = time.time()
        end, find_at = start + FINISH_MAX, start + FIND_X_AFTER
        seen = set()                                 # 결과창이 보이는 동안 읽은 제목 색들 (X 는 기다리지 않고 바로 누름)
        while time.time() < end:
            self._check(stop)
            rect = self._rect(stop)
            if button_state(self._grab_box(sct, rect, cfg["fish_btn"])) in ("fish", "exit"):
                break                                # Fish(또는 이미 다시 던진 Exit)가 보이면 낚시 화면으로 돌아온 것
            if title and "fail" not in seen:
                img = self._grab_box(sct, rect, title, 0.12, 0.05)
                if img.shape == base.shape and float(np.abs(img - base).mean()) > 18:
                    seen.add(classify_title(img))
            if time.time() >= find_at:               # 5초가 지나도 안 닫힘 → 결과창이 다른 자리에 뜬 것 → X 를 찾아서 누름
                find_at = time.time() + 0.5
                if self._click_found_x(sct, rect, cfg, stop):
                    self._wait(0.3, stop)
                    continue
            self._click_ratio(cfg["close_pos"], stop)
            self._wait(FINISH_GAP, stop)
        else:
            self.log(f"Fish button not visible for {FINISH_MAX:g} seconds after closing the result window — checking again", "y")
        # 실패 색(255, 65, 65) · 쓰레기 색(186, 186, 186) 제목이 보였을 때만 그 결과 · 그 밖엔 전부 성공
        # (흰색 · 하늘색 · 다른 빨강 등 물고기마다 제목 색이 달라서 · 결과창이 빨리 닫혀 제목을 못 읽었어도 성공으로 셈)
        # 실패 색은 다른 제목엔 없어서 한 번이라도 보이면 실패 (뜨는 중 흐린 'Failed' 글자는 다른 색처럼 보일 수 있음)
        # 쓰레기 회색은 흐린 성공 글자로도 보일 수 있어서, 성공 글자가 한 번이라도 보였으면 성공
        kind = next((k for k in ("fail", "success", "junk") if k in seen), "success")
        self.stats[kind or "unknown"] += 1
        name = {"success": "Success", "junk": "Junk", "fail": "Failed"}.get(kind, "Result not confirmed")
        self.log(f"Fishing result: {name} · success {self.stats['success']} / junk {self.stats['junk']} / fail {self.stats['fail']}",
                 "g" if kind == "success" else "d")

    def _reel(self, sct, rect, cfg, stop):
        self._set(msg="Reeling")
        box, top_in, bh = self._bar_geom(rect, cfg["bar_region"])
        # 클릭 위치: 바 아래쪽 (게임 UI 버튼이 없는 곳 · 아무 데나 눌러도 릴링됨) · 위치 지정 중이면 마우스를 안 옮김
        if not self.no_focus:
            macro.move_to(box["left"] + box["width"] // 2, box["top"] + box["height"] + int(bh * 3))
        rec = _ReelLog(cfg.get("debug_log"))
        try:
            with macro.fast_timing(priority=False):
                self._reel_loop(sct, box, top_in, bh, cfg, stop, rec)
        finally:
            rec.close()

    def _reel_loop(self, sct, box, top_in, bh, cfg, stop, rec):
        gone_since = None
        ctl = ReelControl(cfg)
        start = time.time()
        dia, dia_at, dia_seen, dia_off = None, 0.0, False, None   # ◇ 신호 · 마지막 확인 · 이번에 본 적 · 사라진 시각
        fixed = False                                # 바 위치를 테두리로 맞췄는지
        snap, snap_at, lost_at = None, 0.0, None     # 찾은 테두리 · 그 자리가 처음 나온 시각 · 맞춘 자리에서 바를 놓친 시각
        xs = box.get("_x", (0, box["width"]))       # 캡처 안에서 바의 가로 범위
        top0, bh0, xs0 = top_in, bh, xs             # 지정한 자리 (다시 맞출 때 기준)
        fill_ref = None                              # 이번 미니게임의 막대 색 (learn_fill)
        grab_box = {k: v for k, v in box.items() if not k.startswith("_")}
        end = start + REEL_MAX
        hwnd, fg_at = macro.roblox_window_cached(), start
        while time.time() < end:
            t0 = time.time()
            self._check(stop)
            if t0 - fg_at > 0.5:                     # 다른 창이 로블록스를 가리면 화면을 잘못 읽음 → 0.5초마다 맨 앞인지 확인
                fg_at = t0
                if hwnd and not self.no_focus and not macro.is_foreground(hwnd):
                    macro.focus(hwnd)
            img = sct.grab(grab_box)
            rgb = _np(bytes(img.bgra), img.width, img.height)
            if not fixed:                            # 테두리로 바 위치(세로 · 가로)를 맞춤 (이번 미니게임 동안 고정)
                found = find_bar_rows(rgb, top0, bh0)
                if found and found[3] - found[2] >= (xs0[1] - xs0[0]) * 0.7 and bh0 * 0.6 <= found[1] <= bh0 * 1.5:
                    # 미니게임 창은 아래에서 올라오며 열림 → 움직이는 중에 맞추면 엉뚱한 줄에 고정됨
                    # 같은 자리가 0.15초 동안 이어져야(창이 멈춰야) 고정
                    if not (snap and all(abs(p - q) <= 1 for p, q in zip(found, snap))):
                        snap, snap_at = found, t0
                    elif t0 - snap_at >= 0.15:
                        fixed = True
                        nt, nh, nx0, nx1 = found
                        if abs(nt - top0) > 1 or abs(nx0 - xs0[0]) > 1 or abs(nx1 + 1 - xs0[1]) > 1:
                            self.log(f"Reeling bar position calibrated (vertical {nt - top0:+d}px · left {nx0 - xs0[0]:+d}px · right {nx1 + 1 - xs0[1]:+d}px)", "d")
                        top_in, bh, xs = nt, nh, (nx0 + 1, nx1)    # 테두리 안쪽만
                else:
                    snap = None
            if fixed and fill_ref is None:           # 이번 미니게임의 막대 색 (바 위치를 맞춘 뒤 한 번)
                fill_ref = learn_fill(rgb[:, xs[0]:xs[1]], top_in, bh)
            a = analyze_bar(rgb[:, xs[0]:xs[1]], top_in, bh, fill_ref)
            if fixed and not a["present"]:           # 맞춘 자리에서 바가 계속 안 보임 → 지정한 자리로 돌아가 다시 맞춤
                lost_at = lost_at or t0
                if t0 - lost_at > 0.3:
                    fixed, snap, lost_at = False, None, None
                    top_in, bh, xs = top0, bh0, xs0
            else:
                lost_at = None
            now = time.time()
            if now - dia_at >= 0.1:                  # ◇ 는 0.1초마다만 봄
                dia_at = now
                rect = macro.client_rect(hwnd) if hwnd else None
                dia = self._diamond_moved(sct, rect, cfg) if rect else None
                if dia:
                    dia_seen, dia_off = True, None
                    self.diamond_ok = True
                elif dia is False and (dia_seen or self.diamond_ok):
                    dia_off = dia_off or now
            # ◇ 가 맞는 걸 아는데 0.5초 넘게 미니게임 자리에 없음 → 미니게임 끝 (바 자리에 뒤 배경 색이 보여도)
            if dia_off and now - dia_off > 0.5:
                return
            if not a["present"]:
                # 바가 안 보여도 ◇ 가 미니게임 자리에 있으면 아직 미니게임 중 (잠깐 가려지거나 잘못 읽힌 화면)
                if dia:
                    gone_since = None
                    time.sleep(0.01)
                    continue
                gone_since = gone_since or now
                if now - gone_since > REEL_GONE:
                    return
                time.sleep(0.01)
                continue
            gone_since = None
            click, m, zone, vel = ctl.step(now, a["marker"], a["zone"], a["w"], a["zones"])
            if click and self.no_focus:
                click = False                        # 위치 지정 창이 떠 있으면 안 누름 (마우스가 선택 창 위에 있음)
            if click:
                macro.mouse_click_here(hold_ms=int(cfg["click_ms"]))
                ctl.clicked(time.time())
            rec.add(now, m, zone, vel, click, a["w"])
            # 게임 화면은 1초에 60번쯤 바뀜 → 그보다 자주 찍어 봐야 같은 화면이라 8ms 에 한 번까지만
            time.sleep(max(0.001, REEL_FRAME - (time.time() - t0)))
        self.log(f"The minigame has not ended for over {REEL_MAX:g} seconds — treating it as stuck and closing", "y")
        self._rescue(dict(DEFAULTS, **(self.get_cfg() or {})), stop)


class ReelControl:
    """릴링 조작 (화면 읽기와 따로 떼어 둔 판단 부분 · 화면 없이도 시험할 수 있게)
    step(시각, 내 위치, 구간, 바 폭) → (누를지, 쓴 내 위치, 쓴 구간, 속도) · 실제로 눌렀으면 clicked(시각)"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.hist = []              # 최근 내 위치 (시각, 위치) — 속도 계산용
        self.vel = 0.0
        self.odd = None             # 방금 튄 것처럼 보인 위치 (다음 화면과 비슷하면 진짜로 받아들임)
        self.zone_ref = None        # 구간 기억 (폭, 가운데, 마지막으로 본 시각)
        self.last_click = 0.0
        self.rose = True            # 마지막 클릭 뒤 올라가기 시작한 게 보였는지
        self.rise_delay = 0.0       # 누른 뒤 올라가는 게 보이기까지 걸린 시간 (평균)
        self.edge_k = 1.0           # 미리 누르는 폭 배율 (0 ~ EDGE_K_MAX)
        self.side = 0               # 내 위치가 구간의 어느 쪽 밖인지 (-1 왼쪽 · 0 안 · 1 오른쪽)

    def clicked(self, t):
        self.last_click, self.rose = t, False

    def _track_zone(self, now, cands, m, w):
        """구간 추적 — 실제 로그에서: 내 위치가 구간 안에 있으면 막대와 겹친 부분 때문에 구간이 왼쪽부터 잘리거나
        아예 안 보이는 화면이 20% 쯤 됐고, 가운데 남은 시간 숫자가 작은 가짜 구간으로 잡히기도 했음
        → 구간 폭 · 위치를 기억해 두고, 맞는 후보만 씀
          · 기억한 구간 근처의 제 크기 후보 → 그대로 (기억 갱신)
          · 내 위치에서 잘린 후보(왼쪽 끝 ≈ 내 위치) → 오른쪽 끝 기준으로 기억한 폭만큼 되살림
          · 그 밖의 작은 조각(숫자 글자 등) · 못 찾음 → 기억한 구간 (1초까지)"""
        ref = self.zone_ref                        # (폭, 가운데, 마지막으로 본 시각)
        if not ref:
            big = [z for z in cands if z[1] - z[0] >= max(8, w * 0.06)]
            if not big:
                return None
            z = max(big, key=lambda z: z[1] - z[0])
            self.zone_ref = (z[1] - z[0], (z[0] + z[1]) / 2, now)
            return z
        rw, rc, rt = ref
        reach = rw * 0.6 + 300 * max(0.0, now - rt)    # 구간이 움직일 수 있는 거리
        full = [z for z in cands if z[1] - z[0] >= rw * 0.7 and abs((z[0] + z[1]) / 2 - rc) <= reach]
        if full:
            z = min(full, key=lambda z: abs((z[0] + z[1]) / 2 - rc))
            zw = z[1] - z[0]
            self.zone_ref = (rw * 0.8 + min(zw, rw * 1.3) * 0.2, (z[0] + z[1]) / 2, now)
            return z
        if m is not None:
            cut = [z for z in cands if abs(z[0] - m) <= max(6, w * 0.02) and z[1] > m
                   and abs(z[1] - (rc + rw / 2)) <= reach]
            if cut:
                right = max(z[1] for z in cut)
                self.zone_ref = (rw, right - rw / 2, now)
                return (int(round(right - rw)), right)
        if now - rt <= 1.0:
            return (int(round(rc - rw / 2)), int(round(rc + rw / 2)))
        self.zone_ref = None
        return None

    def step(self, now, m, zone, w, zones=None):
        cfg, hist = self.cfg, self.hist
        if m is not None:
            # 한 화면만 튀는 값은 버림 (바로 전 두 값과 너무 멀면 무시) — 단, 튄 값이 두 번 연달아 비슷하게 나오면
            # 진짜로 빨리 움직인 것이니 받아들임 (안 그러면 그 뒤 값을 전부 버려서 내 위치를 계속 못 봄)
            jump = w * 0.25
            if len(hist) >= 2 and abs(m - hist[-1][1]) > jump and abs(m - hist[-2][1]) > jump:
                if self.odd is not None and abs(m - self.odd) <= jump * 0.5:
                    hist[:] = [(now, m)]
                    self.odd = None
                else:
                    self.odd, m = m, None
            else:
                self.odd = None
                hist.append((now, m))
                del hist[:-5]
        if m is None and hist and now - hist[-1][0] < 0.1:
            m = hist[-1][1] + self.vel * (now - hist[-1][0])   # 잠깐 못 찾으면 직전 위치 + 속도로 짐작 (0.1초까지만)
        if len(hist) >= 3:
            (t1, x1), (t2, x2) = hist[0], hist[-1]           # 최근 몇 화면의 기울기 (한 화면 차이보다 덜 흔들림)
            if t2 > t1:
                self.vel = self.vel * 0.5 + ((x2 - x1) / (t2 - t1)) * 0.5
        vel = self.vel
        zone = self._track_zone(now, zones if zones is not None else ([zone] if zone else []), m, w)
        # 누르면 힘이 쌓일 수 있음 → 올라가는 중에 마구 누르면 오른쪽으로 튀어나감. 그래서
        #  ① 누른 뒤엔 올라가기 시작하는 게 보일 때까지 다시 안 누름 (게임에 반영되기까지 몇 화면 걸림 · 최대 CLICK_SETTLE)
        #  ② 올라가는 속도 제한: 목표에서 멀리 아래면 빨리 올라가도 되고 가까우면 천천히만 — 이미 그 이상으로 올라가는 중이면 안 누름
        # 미리 누르는 폭 자동 조절: 누른 직후 구간 오른쪽으로 넘어가면 (한 번 누를 때 많이 튀는 물고기) 줄이고,
        # 왼쪽으로 빠지면 (빨리 떨어지는 물고기 · 입력이 늦는 기기) 늘림 — 구간 밖으로 나가는 순간마다 한 번씩
        if m is not None and zone:
            side = 1 if m > zone[1] else (-1 if m < zone[0] - w * 0.01 else 0)
            if side != self.side:
                if side == 1 and now - self.last_click < 0.8:
                    self.edge_k = max(0.0, self.edge_k * 0.7 - 0.05)
                elif side == -1:
                    self.edge_k = min(EDGE_K_MAX, self.edge_k * 1.15 + 0.05)
                self.side = side
        fast = False
        if m is not None and zone and len(hist) >= 3:
            target = reel_target(zone, cfg, w, self.edge_k)
            allow = min(w * RISE_MAX, max(0.0, target - m) * RISE_GAIN)
            fast = vel > max(w * 0.05, allow)
        if self.last_click and not self.rose and len(hist) >= 3 and vel > w * 0.05 and hist[-1][0] > self.last_click:
            self.rose = True
            d = hist[-1][0] - self.last_click
            self.rise_delay = d if not self.rise_delay else self.rise_delay * 0.7 + d * 0.3
        waiting = self.last_click and not self.rose and now - self.last_click < CLICK_SETTLE
        # 눌렀는데도 구간 밖(왼쪽)에서 계속 떨어지는 중이면 올라가는 게 보일 때까지 기다리지 않고 다시 누름
        # (세게 당기는 물고기는 한 번 눌러선 안 올라옴 — 0.2초씩 기다리면 1초에 5번밖에 못 눌러서 놓쳤음)
        if waiting and m is not None and zone and m < zone[0] and vel <= 0 and now - self.last_click >= RECLICK:
            waiting = False
        click = (not waiting and not fast and (now - self.last_click) * 1000 >= cfg["click_gap_ms"]
                 and reel_decision(m, zone, vel, cfg, w, min(LEAD_MAX, self.rise_delay), self.edge_k))
        return bool(click), m, zone, vel


class _ReelLog:
    """릴링 기록 (세부 설정 · 릴링 기록 저장) → 데이터 폴더의 fishing_log.csv
    한 줄 = 한 화면: 시각, 내 위치, 구간 시작, 구간 끝, 속도, 클릭 여부, 바 폭 (문제 확인 · 값 맞추기용)"""

    def __init__(self, on):
        self.f = None
        if not on:
            return
        try:
            import core
            path = core.DATA_BASE / "fishing_log.csv"
            if path.exists() and path.stat().st_size > 5_000_000:      # 너무 커지면 새로
                path.unlink()
            new = not path.exists()
            self.f = open(path, "a", encoding="utf-8")
            if new:
                self.f.write("time,marker,zone_start,zone_end,velocity,click,bar_width\n")
            self.t0 = time.time()
            self.f.write(f"# reel {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        except Exception:
            self.f = None

    def add(self, now, marker, zone, vel, click, w):
        if self.f:
            z0, z1 = zone if zone else ("", "")
            self.f.write(f"{now - self.t0:.3f},{'' if marker is None else round(marker, 1)},{z0},{z1},{vel:.0f},{int(click)},{w}\n")

    def close(self):
        if self.f:
            self.f.close()
            self.f = None
