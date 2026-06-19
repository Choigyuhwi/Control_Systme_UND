"""전원 자동 on(부팅) 시 robot init_pose 자동 산정·주입 (ERR-07).

status_thread 가 매 heartbeat 마다 `check_and_init_pose(robot_id)` 를 호출하고,
오프라인 확정 시 `mark_offline(robot_id)` 를 호출한다.

트리거:
  로봇이 '꺼짐/오프라인' → '켜짐(Sleep=0)+온라인' 으로 올라오는 상승에지(rising edge).
  (백엔드 시작 시점에 이미 켜져 있던 로봇은 baseline 으로 기록만 하고 주입하지 않는다.)

정책:
  - init_pose 소스 우선순위: robot_last_status(마지막 위치) → map_init_pose(맵 등록) → config.INIT_POSE
  - 맵 정합 가드: last_status 의 CurrentFloorId 가 현재 로봇 층과 일치할 때만 last_status 채택
    (다른 층/맵 프레임에 잘못 찍는 것 방지 — ERR-04/05 연계).
  - 주행 중(is_navigating)·미점등(Sleep!=0) 이면 보류.
  - 쿨다운: 한 번 주입 후 AUTO_INIT_POSE_COOLDOWN_SEC 동안 재트리거 금지(플래핑 방지).
  - 주입 후 수렴 검증: /robot/position 가 신선하고 주입 좌표 근처로 수렴했는지 확인.
    실패 시 운영자 알림 로그(error) → 수동 확인 유도.
  - 실제 송신·검증은 별도 worker 스레드에서 수행(status_thread 블로킹 방지).

⚠️ last_status 는 전원 off 동안 로봇이 물리적으로 옮겨졌으면 틀릴 수 있다.
   그래서 자동 주입은 '보조'이며, 수렴 검증 실패 시 운영자에게 알린다.
"""
from __future__ import annotations

import json
import math
import socket
import threading
import time

import app.robot_io.runtime as runtime
from app.robot_io.config import (
    ROBOT_IP,
    RECEIVER_IP,
    RECEIVER_PORT,
    INIT_POSE,
    AUTO_INIT_POSE_ENABLED,
    AUTO_INIT_POSE_COOLDOWN_SEC,
    AUTO_INIT_POSE_SETTLE_SEC,
    AUTO_INIT_POSE_VERIFY_TOLERANCE_M,
)
from app.database.database import SessionLocal
from app.database.models import MapInitPose, RobotLastStatus
from app.logs.service import log_event
from app.user_cache import get_robot_id, get_robot_name, get_robot_business_id

_lock = threading.Lock()
# robot_id → {"prev_powered": bool, "last_trigger_ts": float, "in_progress": bool}
_state: dict[int, dict] = {}


# ── 상태 전이 ─────────────────────────────────────────

def mark_offline(robot_id: int) -> None:
    """오프라인 확정 시 호출 — 다음 온라인 복귀를 상승에지로 잡기 위해 powered=False 로 내림."""
    with _lock:
        st = _state.setdefault(
            robot_id, {"prev_powered": False, "last_trigger_ts": 0.0, "in_progress": False}
        )
        st["prev_powered"] = False


def check_and_init_pose(robot_id: int) -> None:
    """heartbeat 성공 직후 호출. 전원 on 상승에지에서 init_pose 자동 주입을 트리거한다."""
    if not AUTO_INIT_POSE_ENABLED:
        return

    # 런타임 스냅샷 — 락 보유 시간 최소화
    with runtime._lock:
        entry = runtime._runtime.get(robot_id)
        if not entry:
            return
        basic = entry.get("basic_status") or {}
        sleep_val = basic.get("Sleep")

    powered = (sleep_val == 0)  # Sleep=0 == 로봇 켜짐. heartbeat 성공 = 네트워크 online.

    with _lock:
        st = _state.get(robot_id)
        if st is None:
            # 첫 관측: baseline 만 기록(부팅 시 이미 켜져 있던 로봇은 주입하지 않음).
            _state[robot_id] = {
                "prev_powered": powered,
                "last_trigger_ts": 0.0,
                "in_progress": False,
            }
            return

        prev_powered = st["prev_powered"]
        st["prev_powered"] = powered

        if not (powered and not prev_powered):
            return  # 상승에지 아님

        # 쿨다운·중복 가드
        now = time.time()
        if st["in_progress"]:
            return
        if now - st["last_trigger_ts"] < AUTO_INIT_POSE_COOLDOWN_SEC:
            return
        st["last_trigger_ts"] = now
        st["in_progress"] = True

    # 주행 중이면 보류(움직이는 중 좌표 리셋 금지)
    if _is_navigating():
        print(f"[AUTO-INITPOSE] robot {robot_id} 전원 on 감지 — 주행 중이라 보류")
        _clear_in_progress(robot_id)
        return

    print(f"[AUTO-INITPOSE] robot {robot_id} 전원 on 상승에지 감지 → 자동 init_pose 주입 시작")
    t = threading.Thread(
        target=_inject_worker, args=(robot_id,), daemon=True, name=f"auto_initpose_{robot_id}"
    )
    t.start()


# ── 워커(별도 스레드): 소스 결정 → 송신 → 수렴 검증 ──────

def _inject_worker(robot_id: int) -> None:
    try:
        pose, source = resolve_init_pose(robot_id)
        if pose is None:
            print(f"[AUTO-INITPOSE] robot {robot_id} 주입 보류: {source}")
            _alert_manual(robot_id, f"init_pose 자동 산정 불가({source}) — 수동 확인 필요")
            return

        before = runtime.get_position(robot_id) or {}
        print(f"[AUTO-INITPOSE] robot {robot_id} source={source} pose={pose} (before={before})")
        _send_init_pose_via_receiver(pose)

        time.sleep(AUTO_INIT_POSE_SETTLE_SEC)
        after = runtime.get_position(robot_id) or {}

        ok, reason = _verify_converged(pose, after)
        if ok:
            print(f"[AUTO-INITPOSE] robot {robot_id} 수렴 성공 (after={after})")
            log_event(
                "robot", "robot_initpose_auto", "전원 on 자동 init_pose 주입",
                error_json=f"source={source}, pose={pose}",
                robot_id=get_robot_id(), robot_name=get_robot_name(),
                business_id=get_robot_business_id(),
            )
        else:
            print(f"[AUTO-INITPOSE] robot {robot_id} 수렴 실패: {reason} (after={after})")
            _alert_manual(robot_id, f"자동 init_pose 수렴 실패({reason}) — 위치 확인 필요")
    except Exception as e:
        print(f"[AUTO-INITPOSE] robot {robot_id} 처리 오류: {e}")
    finally:
        _clear_in_progress(robot_id)


# ── 소스 결정 ─────────────────────────────────────────

def resolve_init_pose(robot_id: int):
    """init_pose 소스 결정. 반환: (pose_dict | None, source/사유 문자열).

    우선순위: robot_last_status → map_init_pose → config.INIT_POSE
    pose_dict 형식: {"PosX","PosY","PosZ","Yaw"}
    """
    with runtime._lock:
        entry = runtime._runtime.get(robot_id)
        cur_floor = (entry or {}).get("current_floor_id")
        cur_map = (entry or {}).get("current_map_id")

    db = SessionLocal()
    try:
        # 1) robot_last_status (마지막으로 알려진 위치) — 우선
        ls = db.query(RobotLastStatus).filter(RobotLastStatus.RobotId == robot_id).first()
        if ls and ls.PosX is not None and ls.PosY is not None:
            # 맵 정합 가드: 마지막 기록 층 == 현재 층일 때만 채택(맵 프레임 불일치 방지)
            if cur_floor is not None and ls.CurrentFloorId is not None and ls.CurrentFloorId != cur_floor:
                print(
                    f"[AUTO-INITPOSE] robot {robot_id} last_status 층 불일치"
                    f"(last={ls.CurrentFloorId}, cur={cur_floor}) → 다음 소스로"
                )
            else:
                return (
                    {"PosX": ls.PosX, "PosY": ls.PosY, "PosZ": 0.0, "Yaw": ls.PosYaw or 0.0},
                    "last_status",
                )

        # 2) map_init_pose (맵/로봇별 등록 초기위치)
        if cur_map:
            mp = db.query(MapInitPose).filter(
                MapInitPose.RobotId == robot_id,
                MapInitPose.MapId == cur_map,
            ).first()
            if mp:
                return (
                    {"PosX": mp.PosX, "PosY": mp.PosY, "PosZ": 0.0, "Yaw": mp.Yaw},
                    "map_init_pose",
                )

        # 3) config 하드코딩 fallback
        return (dict(INIT_POSE), "config_default")
    finally:
        db.close()


# ── 송신(receiver 경유, POST /robot/initpose 와 동일 경로) ──

def _send_init_pose_via_receiver(pose: dict) -> None:
    """receiver.py(NOS)에 INIT_POSE action 전송. 1회 드롭 대비 2회 재전송."""
    msg = json.dumps({"action": "INIT_POSE", "items": pose}).encode("utf-8")
    for attempt in range(1, 3):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(5.0)
        try:
            sock.sendto(msg, (RECEIVER_IP, RECEIVER_PORT))
            try:
                ack_data, _ = sock.recvfrom(4096)
                ack = json.loads(ack_data.decode("utf-8"))
                print(f"[AUTO-INITPOSE] receiver ACK(시도 {attempt}): {ack}")
                return  # ACK 받으면 성공
            except socket.timeout:
                print(f"[AUTO-INITPOSE] receiver ACK 타임아웃(시도 {attempt})")
        finally:
            sock.close()
    print("[AUTO-INITPOSE] receiver ACK 미수신 — fire-and-forget 으로 간주")


# ── 수렴 검증 ─────────────────────────────────────────

def _verify_converged(pose: dict, after: dict):
    """주입 후 위치가 신선하고 주입 좌표 근처로 수렴했는지. 반환 (ok, reason)."""
    ts = after.get("timestamp", 0)
    if not ts or (time.time() - ts) > 5.0:
        return False, "위치 미수신/stale"
    dx = after.get("x", 0.0) - pose["PosX"]
    dy = after.get("y", 0.0) - pose["PosY"]
    dist = math.hypot(dx, dy)
    if dist > AUTO_INIT_POSE_VERIFY_TOLERANCE_M:
        return False, f"주입 좌표 대비 {dist:.2f}m 벗어남"
    return True, "ok"


# ── 보조 ──────────────────────────────────────────────

def _is_navigating() -> bool:
    try:
        import app.navigation.send_move as nav_mod
        return bool(nav_mod.is_navigating)
    except Exception:
        return False


def _clear_in_progress(robot_id: int) -> None:
    with _lock:
        st = _state.get(robot_id)
        if st:
            st["in_progress"] = False


def _alert_manual(robot_id: int, detail: str) -> None:
    """자동 주입 보류/실패 시 운영자에게 알림(수동 확인 유도)."""
    try:
        log_event(
            "error", "robot_initpose_manual_needed", "로봇 초기 위치 수동 확인 필요",
            error_json=detail,
            robot_id=get_robot_id(), robot_name=get_robot_name(),
            business_id=get_robot_business_id(),
        )
    except Exception as e:
        print(f"[AUTO-INITPOSE] 알림 로그 실패: {e}")
