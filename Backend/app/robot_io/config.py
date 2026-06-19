"""로봇 통신 네트워크 설정 상수."""

# 로봇 본체 (ASDU 프로토콜 엔드포인트)
ROBOT_IP = "10.21.31.103"
ROBOT_PORT = 30000

# receiver.py (로봇 NOS에서 동작하는 중계기)
RECEIVER_IP = "10.21.31.106"
RECEIVER_PORT = 40000

# PC 측 수신 포트
PC_PORT_POS = 35000
PC_PORT_STATUS = 35001
PC_PORT_NAV = 35002

# 폴링 주기
REQ_INTERVAL_POS = 2.0
REQ_INTERVAL_HB = 1.0

# 기본 초기 pose
INIT_POSE = {"PosX": 3.965, "PosY": -2.395, "PosZ": 0.0, "Yaw": -1.664}

# ── 전원 자동 on(부팅) 시 init_pose 자동 주입 (ERR-07) ──
AUTO_INIT_POSE_ENABLED = True          # 자동 주입 기능 on/off
AUTO_INIT_POSE_COOLDOWN_SEC = 120      # 한 번 주입 후 재트리거 금지 구간(플래핑 방지)
AUTO_INIT_POSE_SETTLE_SEC = 3.0        # 주입 후 수렴 대기 시간
AUTO_INIT_POSE_VERIFY_TOLERANCE_M = 0.6  # 주입 좌표 대비 허용 오차(수렴 성공 판정, m)

# ── 모터/드라이버 온도 모니터링 (STATUS 응답의 DeviceTemperature 검사) ──
# 운영 환경의 실제 모터 온도 특성에 맞게 조정한다. 단위는 로봇이 내려주는 값
# (일반적으로 °C) 기준이며, 최초 수신 시 thermal 모듈이 원본 구조를 1회 로깅한다.
MOTOR_TEMP_WARN_C = 60.0       # 경고 임계값(°C) — 실시간 stdout 로그
MOTOR_TEMP_CRITICAL_C = 75.0   # 위험 임계값(°C) — stdout + DB 이벤트/알림
MOTOR_TEMP_VALID_MAX_C = 200.0 # 이 값 초과는 비정상 센서값으로 보고 무시(오탐 방지)
MOTOR_TEMP_WARN_LOG_INTERVAL_SEC = 10.0  # 경고 stdout 로그 최소 간격(폴링 스팸 방지)
